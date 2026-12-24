"""Paths, limits and the active setup. Limits belong to the user: nothing in the factory writes them
except the `factory limits` command."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOME = Path(os.environ.get("FACTORY_HOME", Path.home() / ".software-factory")).expanduser()
TOOLS = HOME / "tools"
KINDS = ("game", "app", "website", "tool")

LIMITS = {
    "week_share": 60,       # % of the weekly Claude plan the factory may use
    "upgrade_share": 5,     # % of that share kept for the upgrade lab
    "project_share": 50,    # % of the projects' share that one project may use
    "at_limit": "wait",     # "wait" for the plan to reset, or "stop" with the best version
}

SETUP = {
    "models": {"lead": "opus", "builder": "opus", "designer": "opus", "critic": "opus",
               "security": "opus", "helper": "sonnet"},
    "effort": {"lead": "high", "builder": "high", "designer": "high", "critic": "medium",
               "security": "high", "helper": "medium"},
    "versions_to_prove": 3,
    "play_test": True,      # big games: try the core action before the rest is built
    "builders": {"small": 1, "medium": 1, "big": 6},   # teams only pay off on big projects
    "good_score": 8,        # on average
    "least_score": 7,       # for each of works, looks, ease and delight
    "extra": {"lead": "", "builder": "", "designer": "", "critic": "", "security": "", "helper": ""},
}


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return copy.deepcopy(default)


def write_json(path: Path, data) -> None:
    """Write through a temporary file, so a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        out[key] = merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def limits() -> dict:
    return merge(LIMITS, read_json(HOME / "limits.json", {}))


def check_limits(values: dict) -> dict:
    for key, low in (("week_share", 1), ("upgrade_share", 0), ("project_share", 1)):
        if not isinstance(values[key], int) or not low <= values[key] <= 100:
            raise ValueError(f"{key} must be a whole number from {low} to 100")
    if values["at_limit"] not in ("wait", "stop"):
        raise ValueError("at_limit must be 'wait' or 'stop'")
    return values


def setup() -> dict:
    return merge(SETUP, read_json(HOME / "setup.json", {}))
