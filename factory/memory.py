"""What the factory remembers: short lessons that helped, and the owner's taste."""
from __future__ import annotations

import time

from .config import HOME, read_json, write_json

LESSONS = HOME / "lessons.json"
TASTE = HOME / "taste.md"
MOST = 60


def recall(kind: str, count: int = 8) -> list[dict]:
    """The most useful lessons for this kind of project."""
    fits = [l for l in read_json(LESSONS, []) if l["kind"] in (kind, "any")]
    return sorted(fits, key=lambda l: (l["helped"] - l["hurt"], l["at"]), reverse=True)[:count]


def learn(kind: str, new: list[dict], used: list[dict], verdicts: dict[str, str]) -> None:
    """Keep new lessons, and score the ones this project used. Lessons that hurt are dropped."""
    lessons = read_json(LESSONS, [])
    for lesson in lessons:
        verdict = verdicts.get(lesson["id"]) if any(u["id"] == lesson["id"] for u in used) else None
        if verdict in ("helped", "hurt"):
            lesson[verdict] += 1
    known = {l["text"].strip().lower() for l in lessons}
    for n, item in enumerate(new[:3]):
        text = " ".join(item["text"].split())[:300]
        if text and text.lower() not in known:
            lessons.append({"id": f"{int(time.time())}-{n}", "kind": kind if item.get("only_this_kind") else "any",
                            "text": text, "helped": 0, "hurt": 0, "at": time.time()})
    lessons = [l for l in lessons if l["hurt"] < l["helped"] + 2]
    lessons.sort(key=lambda l: (l["helped"] - l["hurt"], l["at"]), reverse=True)
    write_json(LESSONS, lessons[:MOST])


def taste() -> str:
    return TASTE.read_text().strip() if TASTE.exists() else ""


def add_taste(text: str, source: str) -> None:
    TASTE.parent.mkdir(parents=True, exist_ok=True)
    old = taste() or "# The owner's taste"
    TASTE.write_text(f"{old}\n\n## {source} ({time.strftime('%d %b %Y')})\n{text.strip()}\n")
