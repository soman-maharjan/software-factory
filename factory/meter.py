"""Tracks how much of the weekly Claude plan the factory has used, from the figures Claude Code reports.

While the factory works, every rise in the plan's weekly use is counted as the factory's. If the user is also
using Claude at that moment, the factory is charged for it too, so it stops early rather than late."""
from __future__ import annotations

import fcntl
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .config import HOME, limits, read_json, write_json


class LimitReached(Exception):
    """A limit was reached. `until` is when it resets, or None when only the user can lift it."""

    def __init__(self, why: str, until: float | None = None, scope: str = "week"):
        super().__init__(why)
        self.why, self.until, self.scope = why, until, scope


class Meter:
    def __init__(self, purpose: str = "projects", run: str = "", home: Path | None = None):
        self.file = (home or HOME) / "usage.json"
        self.purpose, self.run = purpose, run
        self.lock = threading.Lock()
        self.last: float | None = None
        self.blocked_until: float | None = None

    @contextmanager
    def _open(self):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        with self.lock, open(self.file.with_suffix(".lock"), "w") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            data = read_json(self.file, {})
            yield data
            write_json(self.file, data)

    def report(self, info: dict) -> None:
        """Take in one rate_limit_event from Claude Code."""
        windows = info.get("unifiedWindows") or {}
        for window in windows.values():
            if window.get("status") == "rejected":
                self.blocked_until = float(window.get("resetsAt") or time.time() + 1800)
        if info.get("status") == "rejected":
            self.blocked_until = float(info.get("resetsAt") or time.time() + 1800)
        week = windows.get("seven_day")
        if not week or week.get("utilization") is None:
            return
        used, reset = float(week["utilization"]) * 100, int(week.get("resetsAt") or 0)
        with self._open() as data:
            if abs(data.get("reset", 0) - reset) > 3600:   # a new week began
                data.clear()
                data.update(reset=reset, projects=0.0, upgrades=0.0, runs={})
                self.last = None
            seen = max(self.last or 0, data.get("seen", 0)) if self.last is not None else used
            rise = max(0.0, used - seen)
            data[self.purpose] = data.get(self.purpose, 0) + rise
            if self.run:
                data["runs"][self.run] = data["runs"].get(self.run, 0) + rise
            data["seen"] = max(used, seen)
            data["plan_used"] = used
            self.last = used

    def add_cost(self, usd: float) -> None:
        with self._open() as data:
            costs = data.setdefault("list_price", {})
            costs[self.run or self.purpose] = costs.get(self.run or self.purpose, 0) + usd

    def used(self) -> dict:
        return read_json(self.file, {})

    def check(self) -> None:
        """Raise LimitReached when the next Claude session may not start."""
        now = time.time()
        if self.blocked_until and self.blocked_until > now:
            raise LimitReached("Your Claude plan's limit was reached", self.blocked_until, "plan")
        self.blocked_until = None
        data, rule = self.used(), limits()
        reset = data.get("reset")
        if not reset or reset < now:
            return
        share = rule["week_share"]
        lab = share * rule["upgrade_share"] / 100
        if self.purpose == "upgrades":
            if data.get("upgrades", 0) >= lab:
                raise LimitReached("The upgrade lab used its share of this week", reset, "upgrades")
            return
        if data.get("projects", 0) >= share - lab:
            raise LimitReached("The factory used its share of this week", reset, "week")
        cap = (share - lab) * rule["project_share"] / 100
        if self.run and data.get("runs", {}).get(self.run, 0) >= cap:
            raise LimitReached("This project used its share of your week", None, "project")
