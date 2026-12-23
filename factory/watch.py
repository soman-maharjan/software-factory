"""Nothing runs forever: finds what a session left behind, notices work that is stuck, and shows that the factory is alive.

Every program started for a project carries two marks in its environment, so it can be found again even when it has
detached itself. Marks are random, so only the factory's own programs can ever match."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path

STUCK = 3 * 60        # a command that does nothing at all for this long is stopped
SILENT = 6 * 60       # a Claude that says nothing for this long is restarted
TOOL_SILENT = 4 * 60  # the same while it waits for its browser or a web page
FROZEN_TICKS = 30     # half-minute looks without any pulse before the control room itself is restarted

marks: dict[str, str] = {}   # the marks for everything this process starts
pulse: Path | None = None


def beat() -> None:
    """Called by every loop that waits on something watched. When it stops, the supervisor steps in."""
    if pulse:
        try:
            pulse.touch()
        except OSError:
            pass


def _seconds(text: str) -> float:
    days, _, rest = text.rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part.replace(",", "."))
    return total + int(days or 0) * 86400


def table() -> dict[int, tuple[int, float, str]]:
    """Every program now: its parent, the processor time it has used, and its command."""
    done = subprocess.run(["ps", "-axo", "pid=,ppid=,time=,command="], capture_output=True, text=True, errors="replace", timeout=20)
    found = {}
    for line in done.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            try:
                found[int(parts[0])] = (int(parts[1]), _seconds(parts[2]), parts[3])
            except ValueError:
                continue
    return found


def below(root: int, programs: dict) -> set[int]:
    """Everything a program started that still hangs below it."""
    children: dict[int, list[int]] = {}
    for pid, (parent, _, _) in programs.items():
        children.setdefault(parent, []).append(pid)
    found, todo = set(), [root]
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found


def marked(name: str, value: str) -> set[int]:
    """Programs carrying this mark, wherever they are now."""
    mark, mine = re.compile(rf"(?:^|[\s\0]){name}={re.escape(value)}(?:[\s\0]|$)"), {os.getpid(), os.getppid()}
    found = set()
    if Path("/proc/self/environ").exists():
        for file in Path("/proc").glob("[0-9]*/environ"):
            try:
                if mark.search(file.read_text(errors="replace")):
                    found.add(int(file.parent.name))
            except OSError:
                continue
    else:
        done = subprocess.run(["ps", "-axEww", "-o", "pid=,command="], capture_output=True, text=True, errors="replace", timeout=20)
        for line in done.stdout.splitlines():
            pid, _, rest = line.strip().partition(" ")
            if mark.search(rest):
                found.add(int(pid))
    return found - mine


def end(pids: set[int]) -> None:
    """Stop these programs: politely, then for certain."""
    for sig, patience in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 1.0)):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        until = time.monotonic() + patience
        while time.monotonic() < until and any(_there(p) for p in pids):
            time.sleep(0.05)
        pids = {p for p in pids if _there(p)}
        if not pids:
            return


def _there(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def sweep(name: str, value: str) -> int:
    """Stop everything that carries a mark. Returns how many programs had been left behind."""
    total = 0
    for _ in range(3):   # a program may start another one while it is being stopped
        found = marked(name, value)
        if not found:
            break
        found |= {c for pid in found for c in below(pid, table())}
        total += len(found)
        end(found - {os.getpid(), os.getppid()})
    return total


class Effort:
    """Tells whether a command is doing anything, by the processor time it and its helpers use."""

    def __init__(self):
        self.used: dict[int, float] = {}
        self.moved = time.monotonic()

    def quiet_for(self, pids: set[int], programs: dict) -> float:
        now = {p: programs[p][1] for p in pids if p in programs}
        # Programs that only look at a clock or ask "ready yet?" again and again use next to nothing.
        if sum(max(0.0, spent - self.used.get(p, 0.0)) for p, spent in now.items()) >= 0.3:
            self.moved, self.used = time.monotonic(), now
        return time.monotonic() - self.moved

    def restart(self) -> None:
        self.used, self.moved = {}, time.monotonic()


START_APP = """#!/bin/bash
# start-app PORT COMMAND...   Starts a server on its own, waits until it answers, and returns. Never blocks.
port=$1; shift
base="${TMPDIR:-/tmp}/app-$port"
stop-app "$port" >/dev/null 2>&1
(trap "" HUP; PORT=$port exec sh -c "$*") >"$base.log" 2>&1 </dev/null &
echo $! >"$base.pid"
for _ in $(seq 1 180); do
  code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://localhost:$port/" 2>/dev/null)
  if [ "$code" != 000 ] && [ -n "$code" ]; then echo "Running at http://localhost:$port (log: $base.log). Stop it with: stop-app $port"; exit 0; fi
  kill -0 "$(cat "$base.pid")" 2>/dev/null || { echo "It stopped by itself:"; tail -40 "$base.log"; exit 1; }
  sleep 0.5
done
echo "It did not answer within 90 seconds:"; tail -40 "$base.log"; stop-app "$port"; exit 1
"""
STOP_APP = """#!/bin/bash
# stop-app PORT   Stops what start-app started, with everything below it.
base="${TMPDIR:-/tmp}/app-$1"
[ -f "$base.pid" ] || { echo "Nothing was started on $1"; exit 0; }
down() { for c in $(pgrep -P "$1" 2>/dev/null); do down "$c"; done; kill "$1" 2>/dev/null; }
down "$(cat "$base.pid")"; rm -f "$base.pid"; echo "Stopped"
"""


def install(folder: Path) -> None:
    """Give sessions a way to start a server that cannot keep them waiting."""
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in (("start-app", START_APP), ("stop-app", STOP_APP)):
        file = folder / name
        if not file.exists() or file.read_text() != text:
            fresh = folder / f".{name}-{os.getpid()}"
            fresh.write_text(text)
            fresh.chmod(0o755)
            fresh.replace(file)
