"""How the factory improves itself: it learns from the projects you really make.

1. After a project, the saved record shows where time and AI went, what failed and what was done twice. At most one idea comes from it.
2. Only the step the idea changes is done again a few times, from a saved project. Nothing is built just for testing.
3. The idea is tried on your next projects. After about three it stays or goes; if something clearly breaks it goes at once.

An idea can only change the setup (models, effort, team size, a few optional steps, short guidance). It cannot touch the checks, the
critic's standards, the limits or the safety rules: they are not part of what `clean` lets through."""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import time
from pathlib import Path
from statistics import median

from . import config, shop, watch
from .claude import SessionFailed, Team
from .meter import LimitReached, Meter

STATE = config.HOME / "lab.json"
NEEDED = 3        # finished projects to compare with, and projects an idea is tried on
AGAIN = 2         # how often the old way of a step is done again; the saved result counts as one more
TIMES = 3         # how often the new way is done
MORE_AI = 1.3     # the same work can cost twice as much from one run to the next, so small differences mean nothing
WORSE = 0.5       # a drop of this much in the critic's score counts
BROKEN = 2.0      # and a drop of this much is reason enough to stop at once
ROLES = list(config.SETUP["models"])

TEXT = {"type": "string"}
IDEA = {"type": "object", "additionalProperties": False, "required": ["found", "title", "why", "changes"], "properties": {
    "found": {"type": "boolean"}, "title": TEXT, "why": TEXT,
    "changes": {"type": "array", "maxItems": 3, "items": {"type": "object", "additionalProperties": False, "required": ["path", "value"],
                                                          "properties": {"path": TEXT, "value": TEXT}}}}}
MARKS = {"type": "object", "additionalProperties": False, "required": ["marks"], "properties": {"marks": {"type": "array", "items": {
    "type": "object", "additionalProperties": False, "required": ["name", "mark", "why"],
    "properties": {"name": TEXT, "mark": {"type": "integer"}, "why": TEXT}}}}}


def clean(changes: list[dict]) -> dict:
    """Turn proposed changes into a setup patch, keeping only what an idea is allowed to change."""
    patch: dict = {}
    for change in changes:
        keys, value = change["path"].split("."), change["value"].strip()
        if len(keys) == 2 and keys[0] == "models" and keys[1] in ROLES:
            if not value.replace("-", "").replace(".", "").isalnum() or len(value) > 60 or value.startswith("-"):
                continue
        elif len(keys) == 2 and keys[0] == "effort" and keys[1] in ROLES:
            if value not in ("low", "medium", "high", "xhigh"):
                continue
        elif len(keys) == 2 and keys[0] == "extra" and keys[1] in ROLES and keys[1] not in ("critic", "security"):
            value = value[:600]
        elif keys == ["builders", "big"]:
            if not value.isdigit() or not 1 <= int(value) <= 8:
                continue
            value = int(value)
        elif keys == ["versions_to_prove"]:   # you choose between designs, so one is not enough
            if value not in ("2", "3"):
                continue
            value = int(value)
        elif keys == ["play_test"]:
            if value.lower() not in ("true", "false"):
                continue
            value = value.lower() == "true"
        else:
            continue
        spot = patch
        for key in keys[:-1]:
            spot = spot.setdefault(key, {})
        spot[keys[-1]] = value
    return patch


def tell(text: str) -> None:
    print(text)
    if shutil.which("osascript") and not os.environ.get("FACTORY_QUIET"):   # practice runs stay quiet
        subprocess.run(["osascript", "-e", "on run a", "-e", 'display notification (item 1 of a) with title "Software Factory"',
                        "-e", "end run", text[:200]], capture_output=True, timeout=20)


def state() -> dict:
    return {"idea": None, "tried": [], "switches": [], "projects": [], **config.read_json(STATE, {})}


# ---- 1. what the project shows ----

def facts(folder: Path) -> dict:
    """Where time and AI went, from the records every session leaves behind."""
    steps: dict[str, dict] = {}
    for file in sorted((folder / "sessions").glob("*.jsonl")):
        name = re.sub(r"^\d{4}-\d{6}-|-\d+$", "", file.stem)
        step = steps.setdefault(name, {"times": 0, "minutes": 0.0, "usd": 0.0, "unfinished": 0, "errors": 0})
        step["times"] += 1
        ended, usd = False, 0.0
        for line in file.read_text(errors="replace").splitlines():
            if '"result"' not in line and '"is_error"' not in line:
                continue   # most lines; reading them all would be slow
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "result":
                ended = not event.get("is_error")
                step["minutes"] += float(event.get("duration_ms") or 0) / 60000
                usd = max(usd, float(event.get("total_cost_usd") or 0))   # it counts up when a session answers more than once
            elif event.get("type") == "user" and isinstance((event.get("message") or {}), dict):
                parts = (event.get("message") or {}).get("content")
                step["errors"] += sum(1 for p in parts if isinstance(p, dict) and p.get("is_error")) if isinstance(parts, list) else 0
        step["usd"] += usd
        step["unfinished"] += not ended
    for step in steps.values():
        step["minutes"], step["usd"] = round(step["minutes"], 1), round(step["usd"], 2)
    issues = config.read_json(folder / "issues.json", [])
    return {"steps": steps, "minutes": round(sum(s["minutes"] for s in steps.values()), 1),
            "usd": round(sum(s["usd"] for s in steps.values()), 2),
            "repairs": sum(s["times"] for n, s in steps.items() if n.startswith(("fix", "repair"))),
            "unfinished": sum(s["unfinished"] for s in steps.values()),
            "tried_again": sum(1 for i in issues if i.get("tries", 0) > 1),
            "given_up": [g["text"][:200] for g in config.read_json(folder / "gaps.json", [])]}


def wants_idea() -> bool:
    """Only one idea at a time, and only when there is something to compare it with."""
    now = state()
    return bool(config.limits()["upgrade_share"]) and not now["idea"] and not trial(now) and len(now["projects"]) + 1 >= NEEDED


def question(folder: Path, setup: dict) -> str:
    tried = [{k: t[k] for k in ("title", "result")} for t in state()["tried"][-15:]]
    if not wants_idea():
        return "idea: found is false, the rest is empty."
    return f"""idea: at most ONE change that would make the next projects faster or cheaper without making them worse, or clearly better.
Base it only on these figures (AI use in list price): {json.dumps(facts(folder))}
First look for something to take away: a step or guidance that cost much and changed little. Do not lower effort just to save.
The setup now: {json.dumps(setup)}
You may change only: models.<role>, effort.<role> (low, medium, high, xhigh), extra.<role> (at most 3 lines of guidance, empty to remove;
not for critic or security), builders.big (1 to 8), versions_to_prove (2 or 3), play_test (true or false). Roles: {', '.join(ROLES)}.
Already tried: {json.dumps(tried)}
found is false unless the figures clearly point to it. That is a good answer."""


def take_idea(idea: dict | None, setup: dict) -> None:
    patch = clean(idea["changes"]) if idea and idea.get("found") else {}
    if patch and wants_idea() and config.merge(setup, patch) != setup:
        now = state()
        now["idea"] = {"title": idea["title"][:150], "why": idea["why"][:400], "patch": patch}
        config.write_json(STATE, now)


# ---- 2. only the step it changes ----

STEPS = {"lead": ("fix", "repair", "plan"), "critic": ("review", "recheck"), "helper": ("lessons",)}


def saved_step(patch: dict) -> dict | None:
    """A step of an earlier project that shows the difference this change makes, with everything needed to do it again."""
    roles = {role for part in ("models", "effort", "extra") for role in patch.get(part, {})}
    if len(roles) != 1:
        return None
    for name in STEPS.get(next(iter(roles)), ()):
        for run in sorted((config.HOME / "runs").glob("*/run.json"), reverse=True)[:8]:
            info, plan = config.read_json(run, {}), config.read_json(run.parent / "steps/plan.json", {}).get("answer", {})
            for file in sorted((run.parent / "asks").glob("*.json")):
                ask = config.read_json(file, {})
                needs_product = ask.get("inside") or ask.get("browse")
                if not ask.get("label", "").startswith(name) or not ask.get("usd"):
                    continue
                if needs_product and (plan.get("kind") not in ("game", "website") or not ask.get("commit") or not
                                      _has(Path(info["out"]), ask["commit"])):
                    continue
                return {**ask, "out": info["out"]}
    return None


def _has(out: Path, commit: str) -> bool:
    return (out / ".git").exists() and subprocess.run([*shop.GIT, "cat-file", "-e", commit + "^{commit}"], cwd=out,
                                                      capture_output=True, timeout=30).returncode == 0


def do_again(step: dict, setup: dict, place: Path, meter: Meter, log) -> dict:
    """Do one saved step once more, in a copy. Your project is only read."""
    team = Team(meter, setup, lambda text, level="info": log(text), place / "sessions")
    given = {"schema": step["schema"], "write": step["write"], "shell": step["shell"], "label": step["label"]}
    if not step.get("inside") and not step.get("browse"):
        answer = team.ask(step["role"], step["task"], place / "desk", **given)
        return {"answer": answer.data or answer.text, "checks": True, "usd": answer.usd}
    copy = place / "copy"
    shop.git(Path(step["out"]), "clone", "-q", "--no-hardlinks", step["out"], str(copy))
    shop.git(copy, "checkout", "-q", step["commit"])
    known = config.read_json(copy / "factory.json", {})
    if step.get("inside"):
        shop.run(copy, known.get("setup") or "true", 10)
        answer = team.ask(step["role"], step["task"], copy, browse=[], **given)
        fine, said = shop.run(copy, known.get("check") or "false", 10)
        return {"answer": {"said": answer.data, "changed": shop.git(copy, "diff", "--stat")[-1500:]}, "checks": fine, "usd": answer.usd}
    with shop.serve(copy, f"({known['setup']}) && {known['start']}", known.get("path") or "/") as url:
        answer = team.ask(step["role"], step["task"].replace(step["browse"][0], url), place / "desk", browse=[url], **given)
    return {"answer": answer.data, "checks": True, "usd": answer.usd}


def better(old: list[dict], new: list[dict]) -> bool:
    """Not worse and cheaper, or clearly better and not much dearer."""
    if sum(n["checks"] for n in new) / len(new) < sum(o["checks"] for o in old) / len(old):
        return False
    marks, cost = (median(o["mark"] for o in old), median(n["mark"] for n in new)), (median(o["usd"] for o in old), median(n["usd"] for n in new))
    return marks[1] >= marks[0] and cost[1] < cost[0] or marks[1] >= marks[0] + 1 and cost[1] <= cost[0] * MORE_AI


def test_step(idea: dict, setup: dict, log) -> bool | None:
    """True or False when the step shows it, None when no saved step can show the difference."""
    step = saved_step(idea["patch"])
    if not step:
        return None
    folder = config.HOME / "lab" / time.strftime("%Y%m%d-%H%M%S")
    meter = Meter("upgrades")
    log(f"Trying an idea on one saved step ({step['label']}): {idea['title']}")
    try:
        old = [{"answer": step["answer"], "checks": True, "usd": step["usd"]}] if not step.get("inside") else []
        old += [do_again(step, setup, folder / f"old-{n}", meter, log) for n in range(AGAIN + bool(step.get("inside")))]
        new = [do_again(step, config.merge(setup, idea["patch"]), folder / f"new-{n}", meter, log) for n in range(TIMES)]
        everything = old + new
        random.shuffle(everything)   # so the judge cannot tell which is which
        for n, one in enumerate(everything):
            one["name"] = f"R{n + 1}"
        marks = Team(meter, setup, lambda text, level="info": log(text), folder / "sessions").ask("critic", f"""The same task was done several
times. Give each result a mark from 0 to 10 for how well it does the task: true, complete, specific and useful. Equal work gets equal marks.
<task>
{step['task'][-6000:]}
</task>
Results: {json.dumps([{"name": o["name"], "result": o["answer"], "checks pass": o["checks"]} for o in everything], ensure_ascii=False)[:60000]}""",
                                                                                                     folder / "desk", schema=MARKS, label="judge").data["marks"]
        said = {m["name"]: m["mark"] for m in marks}
        for one in everything:
            one["mark"] = said.get(one["name"], 0)
        return better(old, new)
    finally:
        for copy in folder.glob("*/copy"):
            shutil.rmtree(copy, ignore_errors=True)


# ---- 3. on real projects ----

def trial(now: dict | None = None) -> dict | None:
    """The change that is being tried on real projects, if there is one."""
    return next((s for s in reversed((now or state())["switches"]) if s.get("trying") and not s.get("undone")), None)


def undo(why: str = "") -> str:
    """Go back to the setup before the last switch."""
    now = state()
    switch = next((s for s in reversed(now["switches"]) if not s.get("undone")), None)
    if not switch:
        return "There is no upgrade to undo."
    config.write_json(config.HOME / "setup.json", switch["before"])
    switch.update(undone=time.time(), trying=False)
    now["tried"].append({"title": switch["title"], "result": why or "the owner took it back", "at": time.time()})
    config.write_json(STATE, now)
    return f"Undone: {switch['title']}. The earlier way of working is back."


def after_project(folder: Path) -> None:
    """Remember how a real project went, and decide about the change that is being tried."""
    info = config.read_json(folder / "run.json", {})
    seen = facts(folder)
    now = state()
    if any(p["run"] == folder.name for p in now["projects"]):
        return   # changes after the end are not a new project
    plan = config.read_json(folder / "steps/plan.json", {}).get("answer", {})
    now["projects"].append({"run": folder.name, "at": time.time(), "kind": plan.get("kind"), "size": plan.get("size"),
                            "score": info.get("score", 0), "gaps": len(info.get("gaps", [])), "trial": info.get("trial"),
                            **{k: seen[k] for k in ("minutes", "usd", "repairs")}})
    now["projects"] = now["projects"][-60:]
    config.write_json(STATE, now)
    decide()


def project_broke(folder: Path) -> None:
    """A project could not be finished. If it was trying a change, the change goes."""
    now, info = state(), config.read_json(folder / "run.json", {})
    switch = trial(now)
    if switch and info.get("trial") == switch["at"]:
        tell("A project could not be finished with the change that was being tried. " + undo("a project broke"))


def decide() -> None:
    now = state()
    switch = trial(now)
    if not switch:
        return
    after = [p for p in now["projects"] if p.get("trial") == switch["at"]]
    before = [p for p in now["projects"] if p["at"] < switch["at"]]
    if not after or not before:
        return
    alike = [p for p in before if (p["kind"], p["size"]) in {(a["kind"], a["size"]) for a in after}]
    before = (alike if len(alike) >= NEEDED else before)[-5:]
    middle = lambda projects, what: median(p[what] for p in projects)
    if after[-1]["score"] <= middle(before, "score") - BROKEN:
        tell("The last project came out clearly worse with the change that was being tried. " + undo("a project came out clearly worse"))
        return
    if len(after) < NEEDED:
        return
    worse = [text for wrong, text in (
        (middle(after, "score") <= middle(before, "score") - WORSE, "lower scores"),
        (middle(after, "repairs") >= middle(before, "repairs") + 2, "more repairs"),
        # Different sizes of project cannot be compared on cost.
        (len(alike) >= NEEDED and middle(after, "usd") > middle(before, "usd") * MORE_AI, "more AI use"),
        (len(alike) >= NEEDED and middle(after, "minutes") > middle(before, "minutes") * MORE_AI, "slower work")) if wrong]
    if worse:
        tell(f"After {len(after)} projects: {', '.join(worse)}. " + undo(", ".join(worse)))
        return
    switch["trying"] = False
    now["tried"].append({"title": switch["title"], "result": "kept", "at": time.time()})
    config.write_json(STATE, now)
    tell(f"Kept after {len(after)} projects: {switch['title']}. To take it back: factory undo")


def upgrade(log=print) -> str:
    """Take the idea the last project gave, try it on its step, and then on the next real projects."""
    now, setup = state(), config.setup()
    if trial(now):
        done = len([p for p in now["projects"] if p.get("trial") == trial(now)["at"]])
        return f"Being tried on your projects ({done} of {NEEDED}): {trial(now)['title']}"
    idea = now["idea"]
    if not idea:
        return f"There is no idea to try. They come from your finished projects, once there are {NEEDED} of them."
    try:
        good = test_step(idea, setup, log)
    except LimitReached as problem:
        return f"{problem.why}. The idea is kept for later."
    except (SessionFailed, RuntimeError, subprocess.SubprocessError, OSError, KeyError) as problem:
        log(f"The trial of the step did not work: {str(problem)[:200]}")
        good = False
    finally:
        watch.beat()
    now = state()
    now["idea"] = None
    if good is False:
        now["tried"].append({"title": idea["title"], "result": "no better on its own step", "at": time.time()})
        config.write_json(STATE, now)
        return f"'{idea['title']}' was no better on its own step, so nothing changed."
    before = config.read_json(config.HOME / "setup.json", {})
    now["switches"].append({"title": idea["title"], "why": idea["why"], "before": before, "patch": idea["patch"], "at": time.time(), "trying": True})
    config.write_json(config.HOME / "setup.json", config.merge(before, idea["patch"]))
    config.write_json(STATE, now)
    text = f"New way of working, on trial for your next {NEEDED} projects: {idea['title']}. To take it back: factory undo"
    tell(text)
    return text
