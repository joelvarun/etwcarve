# etwcarve

Solves for the smallest ETW filter that still delivers the Windows trace events you asked for, then captures with it and proves what it dropped.

## The problem

Event Tracing for Windows gives a trace session exactly three knobs per provider: a level, a `MatchAnyKeyword` mask and a `MatchAllKeyword` mask. You want five event types; the provider declares 753; you get whatever those three numbers happen to let through.

In practice nobody solves this. The shipped collectors make it worse:

- `logman create trace -p "Provider"` with no keyword argument enables every keyword at every level. That is the default, and it is what most people run.
- The careful alternative is to read the keyword table out of `wevtutil gp` and OR together the keywords of the events you want. That is the recipe the documentation leads you to, and it is frequently far from optimal, because an event keyword is a set of bits and you only need to match one of them.
- `logman`, `xperf` and `wpr` cannot set `MatchAllKeyword` at all. The ETW runtime has honoured it since Vista. No shipped collector exposes it.

The cost is not abstract. On the machine this was built on, one trace session over four providers recorded 92,450 events under a fixed workload. 87,167 of them were events nobody asked for: buffers filled, events dropped, and an analyst scrolling past a quarter million TCP timer records to find five connection attempts.

## What it does

`etwcarve` reads the real publisher manifests off the local machine, takes a description of the events you actually want, and solves for the (level, MatchAnyKeyword, MatchAllKeyword) triple that delivers all of them while minimising everything else. It then runs the capture itself, through `StartTraceW` and `EnableTraceEx2`, because that is the only way to set the mask it computed.

Four steps:

1. **Harvest.** `wevtutil gp <name> /ge:true` for all 1268 publishers, parsed into 926 providers and 56,059 event descriptors with their keyword masks and levels. Cached.
2. **Measure, optionally.** One capture with every keyword on, counted per descriptor with `tracerpt`, gives the volume each descriptor actually produces on this machine. Manifests say nothing about volume, and the distribution is brutally skewed: one Kernel-File descriptor was 50 percent of that provider's traffic.
3. **Carve.** Two of the three knobs have closed forms. The third is a weighted hitting set over keyword bits, solved exactly as a MILP with HiGHS.
4. **Verify.** Capture again with the carved filter and count what arrived, so the claim is measured rather than asserted.

## Why it is interesting

**The level and MatchAllKeyword have closed forms, and they are provable.** The delivered set is monotone in the session level, so the smallest level that keeps every target is optimal. `MatchAllKeyword` passes an event only if every bit of the mask is in the event's keyword, so the delivered set shrinks monotonically as bits are added; every keyword-bearing target must contain the whole mask, which bounds it by the intersection of the target keywords, and that bound is feasible. The bound never mentions `MatchAnyKeyword`, so the two masks decouple and only one of them is hard.

**What is left is genuinely NP-hard.** Choosing `MatchAnyKeyword` means hitting every target keyword mask while touching as little other traffic as possible: a weighted red-blue hitting set. It is solved exactly, and 25 randomised instances are checked against brute-force enumeration of every expressible filter in the test suite.

**MatchAllKeyword is free capacity nobody uses.** It is usable in 1637 of 2059 corpus scenarios. On the TCP scenario it takes measured collateral from 11,934 events to 2,778 on its own, before any solving.

**Two findings came out of the measurements, and both change what the tool does.**

*A provider can go silent if MatchAllKeyword carries bits it does not name.* `Microsoft-Windows-Kernel-File` declares its channel bit `0x8000000000000000` on every one of its events, and the trace confirms it is emitted. Put that bit in `MatchAllKeyword` and the provider delivers nothing: 1415 events with the bit cleared, 0 with it set, same workload, same `MatchAnyKeyword`. A provider is free to inspect the mask in its own enable callback, and this one evidently rejects what it cannot name. `etwcarve` therefore clips `MatchAllKeyword` to the named keyword bits by default, which costs nothing measurable because a channel bit is on every event of its channel and so excludes nothing by itself.

*Do not read event metadata with `/gm:true`.* It resolves message strings, and those strings are multi-line; their indented lines are indistinguishable from the key/value records around them. It silently truncated 7796 of 56,059 descriptors before the parser was hardened.

## Architecture

FigJam board: https://www.figma.com/board/61zdFqQU6a61FCsusE9rWM

The diagram shows the two inputs that meet in the solver, the manifest side and the measured-volume side, and how the one filter it produces splits between collectors that can express it and collectors that cannot.

```mermaid
graph TD
  A["targets: the events you want"] --> S["solver"]
  B["manifest: keyword mask and level per descriptor"] --> S
  C["profile: measured events per descriptor"] --> S
  S --> L1["level = largest target level"]
  S --> L2["MatchAll = target keyword intersection, named bits only"]
  S --> L3["MatchAny = exact weighted hitting set, MILP"]
  L1 --> F["filter"]
  L2 --> F
  L3 --> F
  F --> E["logman, xperf, wprp: MatchAny only"]
  F --> R["EnableTraceEx2: all three"]
  R --> V["verify by capture"]
```

## Results

![Before vs After](docs/before_after.png)

The metric is collateral events: events the session actually wrote to disk that were not in the target set. Four scenarios run against four different providers in one session, under a fixed 60-iteration workload that spawns processes, opens loopback TCP sockets and creates, renames and deletes files. Three repetitions per strategy, strategy order rotated between repetitions so a machine that gets busier over the run does not hand one strategy a quieter minute. Medians reported. Zero events were lost in any capture.

The baseline is what a collector does when you name a provider and nothing else: every keyword, every level. Against it, solving both masks removes 92.5 percent of the collateral, 87,167 events down to 6,549, while every target event still arrives (6,499 targets at the baseline, 6,495 carved, the difference being workload jitter). Whole-session volume falls from 92,450 events to 12,794.

Against the stronger baseline, the manual union of named keywords, the cut is 87.7 percent. Per scenario, measured collateral events:

| scenario | provider | collector default | manual union | exact MatchAny only | exact, both masks |
|---|---|---|---|---|---|
| tcp-connection-lifecycle | TCPIP | 39,429 | 11,934 | 2,714 | **1,493** |
| file-write-provenance | Kernel-File | 32,785 | 36,023 | 0 | **0** |
| process-provenance | Kernel-Process | 8,770 | 776 | 747 | **747** |
| socket-connect | Winsock-AFD | 6,183 | 4,504 | 4,025 | **4,309** |

Three of those rows need saying plainly.

**file-write-provenance is where the manual recipe fails hardest, and it fails invisibly.** `Create` carries `KERNEL_FILE_KEYWORD_CREATE | KERNEL_FILE_KEYWORD_FILEIO`. ORing the target keywords therefore sets `FILEIO`, and `FILEIO` alone is the keyword on 26 of the provider's 43 descriptors, including `OperationEnd`, `Read`, `Write`, `Cleanup` and `QueryInformation`. Hitting `CREATE` instead covers the same target and admits none of them. The manual union measured no better than enabling everything (its 36,023 against 32,785 is machine noise, per-repetition ranges 32,490 to 36,617 and 32,459 to 32,887, both carrying the same dominant descriptors). The carved filter captured zero collateral events in all three repetitions.

**socket-connect has no headroom, and the tool says so.** Every Winsock-sourced AFD event carries exactly one named keyword, `AFD_KW_SOURCE_WINSOCK`, so no keyword filter can separate `AfdConnect` from `AfdReceive`. All three non-default strategies land on the same 25 collateral descriptors and the 4,025 against 4,309 spread is run-to-run variance, not a result. This is what the answer looks like when keyword filtering is the wrong instrument; event-id filtering is.

**process-provenance is where the manual recipe is already optimal.** `PROCESS` and `IMAGE` are disjoint single-bit keywords, the union is the hitting set, and the solver returns the same `0x50`. The gain over the collector default is still a factor of 11.

### Across every publisher on the machine

`scripts/run_corpus_eval.py` carves 2,059 scenarios over 323 publishers from the manifests alone, counting event descriptors rather than measured events. No privileges, about 11 seconds, every MILP proved optimal.

| strategy | total collateral descriptors | mean cut vs default | mean cut vs manual union |
|---|---|---|---|
| collector default | 281,382 | | |
| manual union | 132,820 | 47.9% | |
| exact, MatchAny only | 100,893 | 54.9% | 12.6% |
| exact, both masks | 94,858 | 55.7% | 15.2% |

The median cut against the manual union is 0 percent, and that is the honest shape of the result: on a single-task target in a provider with disjoint single-bit keywords, ORing the keywords is already the optimum, and there is nothing to win. The gains concentrate: exact strictly beats the manual union on 505 of 2,059 scenarios and beats the best `MatchAnyKeyword`-only filter on 253. 255 scenarios carve to zero collateral against 198 for the manual union. Scenarios weighted by measured volume, as in the live run above, move much further than these descriptor counts, because the descriptors a good filter drops are the high-volume ones.

## Running it

Python 3.10 or newer on Windows. `wevtutil` and `tracerpt` ship with Windows.

```
pip install -r requirements.txt
```

Listing and inspecting providers needs no privileges. The first command harvests the manifest cache, which takes about 30 seconds.

```
python -m etwcarve.cli providers --grep kernel
python -m etwcarve.cli show Microsoft-Windows-Kernel-File
```

Carving needs no privileges either, since it only reads manifests:

```
python -m etwcarve.cli carve Microsoft-Windows-Kernel-File ^
    --tasks Create CreateNewFile DeletePath RenamePath SetLinkPath
```

Measuring and capturing need an elevated prompt, because ETW sessions do. Build a volume profile while your own workload runs, then carve against it:

```
python -m etwcarve.cli measure Microsoft-Windows-TCPIP --seconds 15 --out profile.json
python -m etwcarve.cli carve Microsoft-Windows-TCPIP --ids 1017 1033 1034 1038 1043 ^
    --profile profile.json --emit c
python -m etwcarve.cli session Microsoft-Windows-TCPIP --ids 1017 1033 1034 1038 1043 ^
    --profile profile.json --seconds 15 --etl carved.etl
```

Reproducing the two results in this README:

```
python scripts/run_corpus_eval.py                      # no privileges, about 11s
python scripts/run_live_eval.py --reps 3 --iterations 60   # needs an elevated prompt
python scripts/make_chart.py
```

Tests need neither privileges nor a capture, apart from one that reads a real publisher:

```
python -m pytest tests/ -q
```

## Example output

Carving the TCP connection lifecycle out of a 753-descriptor provider:

```
> python -m etwcarve.cli carve Microsoft-Windows-TCPIP --ids 1017 1033 1034 1038 1043 --emit c
Microsoft-Windows-TCPIP
11 target descriptors out of 753, ids 1017,1033,1034,1038,1043

strategy         level  MatchAnyKeyword      MatchAllKeyword        collateral  proven
all-keywords     0      0x0000000000000000   0x0000000000000000            742
union            4      0x0000001400000486   0x0000000000000000            321
exact-any-only   4      0x0000000000000004   0x0000000000000000             76     yes
union+all        4      0x0000001400000486   0x0000000000000404             75
exact            4      0x0000001400000002   0x0000000000000404             69     yes

collateral descriptors: 742 with every keyword on, 69 carved
reduction: 90.7%

--- c ---
EnableTraceEx2(
    session,                      // from StartTraceW
    &Guid_Microsoft_Windows_TCPIP,  // Microsoft-Windows-TCPIP
    EVENT_CONTROL_CODE_ENABLE_PROVIDER,
    4,                            // Level
    0x0000001400000002ULL,            // MatchAnyKeyword
    0x0000000000000404ULL,            // MatchAllKeyword
    0, NULL);
```

Asking for `--emit logman` on the same target prints the command and then tells you what it costs you:

```
warning: logman cannot set MatchAllKeyword, so this command is the
  MatchAnyKeyword-only plan instead: 76 collateral descriptors rather
  than 69. Use --emit c or --emit python for the full filter.
```

And the live harness, abbreviated, where `name=targets+collateral`:

```
phase 3: capturing with each filter, 3 repetitions
  rep0 all-keywords    total=  85980 bytes= 18087936 lost=0  tcp-=637+33897 file=4736+32785 proc=879+8312 sock=310+5526
  rep0 union           total=  54972 bytes= 13631488 lost=0  tcp-=639+10931 file=4710+32490 proc=911+776  sock=310+4387
  rep0 exact-any-only  total=  13724 bytes= 12845056 lost=0  tcp-=642+2410  file=4790+0     proc=881+840  sock=314+4025
  rep0 exact           total=  12794 bytes= 12845056 lost=0  tcp-=645+1197  file=4960+0     proc=879+747  sock=313+4511
```

## Limits

Keyword filtering cannot do better than the keyword algebra allows, and `socket-connect` above is what that looks like. ETW does support an event-id filter through `EVENT_FILTER_DESCRIPTOR`, capped at 64 ids per provider; `etwcarve` does not use it, and it would make those cases exact.

The volume profile describes the machine and workload it was measured on. Descriptors that never fired are weighted at 0.5 rather than 0 so the solver still prefers a smaller event surface rather than betting everything on the profile, but a filter carved against one workload is tuned to that workload. Re-measure when the workload changes.

`MatchAllKeyword` is clipped to the provider's named keyword bits by default, for the Kernel-File reason above. Pass `allow_reserved=True` to `carve.max_match_all` to keep the unnamed bits, which is the only way to discriminate between the channels of a multi-channel provider, and verify by capture before trusting it.

## Layout

```
etwcarve/manifest.py   read publisher manifests through wevtutil
etwcarve/model.py      event descriptors and the exact ETW filter predicate
etwcarve/select.py     resolve a target description against a manifest
etwcarve/carve.py      the two lemmas and the MILP
etwcarve/session.py    StartTraceW and EnableTraceEx2 through ctypes
etwcarve/capture.py    count what an etl actually contains, via tracerpt
etwcarve/emit.py       render the filter for logman, xperf, wpr, C or Python
etwcarve/cli.py        command line
scripts/               corpus evaluation, live evaluation, chart
examples/              the four scenarios and the workload they run against
```

## License

MIT
