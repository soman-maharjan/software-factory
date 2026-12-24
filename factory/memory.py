"""What the factory remembers: short lessons that helped, and the owner's taste."""
from __future__ import annotations

import time

from .config import HOME, read_json, write_json

LESSONS = HOME / "lessons.json"
TASTE = HOME / "taste.md"
MOST = 60
PROVEN = 3   # a lesson is used once this many projects support it


def _fits(kind: str) -> list[dict]:
    return [l for l in read_json(LESSONS, []) if l["kind"] in (kind, "any")]


def recall(kind: str, count: int = 8) -> list[dict]:
    """The most useful lessons for this kind of project. Only what several projects confirmed is used."""
    fits = [l for l in _fits(kind) if len(l["seen_in"]) >= PROVEN]
    return sorted(fits, key=lambda l: (l["helped"] - l["hurt"], l["at"]), reverse=True)[:count]


def waiting(kind: str, count: int = 15) -> list[dict]:
    """New lessons that still need proof from other projects."""
    return sorted((l for l in _fits(kind) if len(l["seen_in"]) < PROVEN), key=lambda l: (len(l["seen_in"]), l["at"]), reverse=True)[:count]


def learn(kind: str, project: str, new: list[dict], confirmed: list[str], used: list[dict], verdicts: dict[str, str]) -> None:
    """Hold new lessons back until other projects confirm them, and drop used ones that hurt."""
    lessons = read_json(LESSONS, [])
    for lesson in lessons:
        verdict = verdicts.get(lesson["id"]) if any(u["id"] == lesson["id"] for u in used) else None
        if verdict in ("helped", "hurt"):
            lesson[verdict] += 1
        if lesson["id"] in confirmed and project not in lesson["seen_in"]:
            lesson["seen_in"].append(project)
    known = {l["text"].lower() for l in lessons}
    for n, item in enumerate(new[:2]):
        text = " ".join(item["text"].split())[:160]
        if text and text.lower() not in known:
            lessons.append({"id": f"{int(time.time())}-{n}", "kind": kind if item.get("only_this_kind") else "any",
                            "text": text, "helped": 0, "hurt": 0, "seen_in": [project], "at": time.time()})
    lessons = [l for l in lessons if l["hurt"] < l["helped"] + 2]
    lessons.sort(key=lambda l: (len(l["seen_in"]), l["helped"] - l["hurt"], l["at"]), reverse=True)
    write_json(LESSONS, lessons[:MOST])


def taste() -> str:
    return TASTE.read_text().strip() if TASTE.exists() else ""


def add_taste(text: str, source: str) -> None:
    TASTE.parent.mkdir(parents=True, exist_ok=True)
    old = taste() or "# The owner's taste"
    TASTE.write_text(f"{old}\n\n## {source} ({time.strftime('%d %b %Y')})\n{text.strip()}\n")
