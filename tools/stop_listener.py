#!/usr/bin/env python3
"""Stop uid-0 shell listeners left behind on the unit.

`openO4` now tears its own listener down in `close()`. This tool is for leftovers
from older runs (the `4444` a `spawn_o4` session left, or the untagged `10000`
from before teardown existed) and for a process that was killed mid-session.

The subtlety it exists for: each listener is `(while true; do nc -l -p PORT -e sh;
sleep 1; done)`. Killing the `nc` is not enough — the loop respawns it a second
later, so the listener appears to survive the kill. The loop must go first.

    python3 tools/stop_listener.py             # list what it found, change nothing
    python3 tools/stop_listener.py --yes       # stop shell listeners

This kills processes on the unit. It reads and writes nothing else: no `dd`, no
`setprop`, no block-device or boot interaction.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openo4 import duml  # noqa: E402

PS_LINE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(.*)$")
SHELL_LISTENER = re.compile(r"nc -l -p (\d+).*-e /system/bin/sh")


def _processes(transport: "duml.Transport") -> list[tuple[int, int, str]]:
    text = transport.run("ps -A -o PID,PPID,ARGS 2>/dev/null", timeout=20.0)
    procs: list[tuple[int, int, str]] = []
    for line in text.splitlines():
        m = PS_LINE.match(line)
        if m:
            procs.append((int(m.group(1)), int(m.group(2)), m.group(3)))
    return procs


def _find_shell_listeners(procs: list[tuple[int, int, str]]):
    """Return (loops, listeners): the respawning parents, and the `nc` children."""
    by_pid = {pid: args for pid, _ppid, args in procs}
    listener_ports = {}
    for pid, _ppid, args in procs:
        m = SHELL_LISTENER.search(args)
        if m:
            listener_ports[pid] = int(m.group(1))

    # The parent of a listener is the loop that respawns it. Its argv is only
    # `sh` — the `while true` body was fed in as a command line, not as argv — so
    # identity comes from the child relationship, not from the text.
    loops: dict[int, int] = {}
    for pid, ppid, _args in procs:
        if pid in listener_ports and ppid > 1:
            parent = by_pid.get(ppid, "")
            if parent == "sh" or "sh -c" in parent:
                loops[ppid] = listener_ports[pid]
    return loops, listener_ports


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="stop leftover uid-0 shell listeners")
    ap.add_argument("--yes", action="store_true", help="actually kill them (default: list only)")
    args = ap.parse_args(argv)

    transport = duml.open_transport()
    try:
        procs = _processes(transport)
        loops, listeners = _find_shell_listeners(procs)

        if not listeners:
            print("no shell listeners found — nothing to stop.")
            return 0

        print(f"found {len(listeners)} shell listener(s) on ports "
              f"{sorted(listeners.values())}")
        for pid, port in loops.items():
            print(f"  loop      pid {pid}  (respawns the listener on {port})")
        for pid, port in listeners.items():
            print(f"  listener  pid {pid}  port {port}")

        if not args.yes:
            print("\nread-only pass — rerun with --yes to stop these.")
            return 0

        # Loops first. Killing a child alone only schedules its return.
        if loops:
            print(f"\nstopping loops: {' '.join(str(p) for p in loops)}")
            transport.run(f"kill {' '.join(str(p) for p in loops)} 2>/dev/null",
                          timeout=10.0)
            time.sleep(1.2)   # longer than the loop's `sleep 1`

            procs = _processes(transport)
            again_loops, again_listeners = _find_shell_listeners(procs)
            if set(again_listeners) - set(listeners):
                print("  WARNING: a listener came back — something else is respawning it: "
                      f"{sorted(set(again_listeners) - set(listeners))}")
            else:
                print("  loops stopped; no listener respawned")

        if listeners:
            print(f"stopping listeners: {' '.join(str(p) for p in listeners)}")
            try:
                transport.run(f"kill {' '.join(str(p) for p in listeners)} 2>/dev/null",
                              timeout=10.0)
            except duml.TransportError:
                # Expected when the process serving this connection is among them.
                print("  connection closed by the kill (expected)")

        time.sleep(0.5)
        print("\nverify from the DUML side (an ADB shell cannot see these processes — "
              "SELinux hides the dji_services domain):")
        print("  python3 tools/stop_listener.py            # should report nothing")
        print("  cat /proc/net/tcp | grep <PORT-in-hex>    # should print nothing")
        return 0
    finally:
        transport.close()


if __name__ == "__main__":
    sys.exit(main())
