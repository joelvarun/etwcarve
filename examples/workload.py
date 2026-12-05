"""A small, repeatable workload that makes the demo providers emit.

Each iteration spawns a process, opens and closes two loopback TCP sockets,
resolves a name, and creates, writes and deletes a file. Iteration count is
fixed rather than a duration so every capture does the same amount of work.
"""
from __future__ import annotations

import os
import socket
import subprocess
import tempfile

PORTS = (135, 445)


def run(iterations: int = 60) -> dict:
    scratch = os.path.join(tempfile.gettempdir(), "etwcarve-workload")
    os.makedirs(scratch, exist_ok=True)
    spawned = connected = files = 0
    for i in range(iterations):
        subprocess.run(["cmd", "/c", "ver"], capture_output=True)
        spawned += 1
        for port in PORTS:
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=0.15)
                sock.sendall(b"\x00" * 64)
                sock.close()
                connected += 1
            except OSError:
                pass
        try:
            socket.getaddrinfo("localhost", 80)
        except OSError:
            pass
        path = os.path.join(scratch, "w%d.tmp" % (i % 8))
        with open(path, "wb") as fh:
            fh.write(b"x" * 4096)
        os.replace(path, path + ".done")
        os.remove(path + ".done")
        files += 1
    return {"iterations": iterations, "processes": spawned,
            "connections": connected, "files": files}


if __name__ == "__main__":
    print(run())
