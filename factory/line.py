"""The build line: plan, prove, build, critique, finish. Every finished step is saved, so a restart goes on from there."""
from __future__ import annotations

import json
import random
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

from . import config, memory, shop, watch
from .claude import SessionFailed, Skipped, Team
from .meter import LimitReached, Meter


def obj(**props) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def many(item: dict, low: int = 0, high: int = 40) -> dict:
    return {"type": "array", "items": item, "minItems": low, "maxItems": high}


TEXT, YES, WHOLE = {"type": "string"}, {"type": "boolean"}, {"type": "integer"}
PLAN = obj(name=TEXT, kind={"enum": list(config.KINDS)}, size={"enum": ["small", "medium", "big"]}, summary=TEXT,
           person=TEXT, promises=many(TEXT, 3, 40), look=TEXT, riskiest=TEXT,
           versions=many(obj(title=TEXT, idea=TEXT), 3, 3))
PARTS = obj(waves=many(many(obj(id=TEXT, title=TEXT, owns=many(TEXT, 1), work=TEXT, contract=TEXT), 1, 6), 0, 6),
            joins=many(obj(between=TEXT, owner=TEXT)), notes=TEXT)
ISSUE = obj(title=TEXT, severity={"enum": ["blocker", "major", "minor"]}, where=TEXT, steps=TEXT, expected=TEXT,
            actual=TEXT)
REVIEW = obj(works=WHOLE, looks=WHOLE, ease=WHOLE, delight=WHOLE, issues=many(ISSUE), summary=TEXT)
RECHECK = obj(results=many(obj(id=TEXT, fixed=YES, seen=TEXT)), new_issues=many(ISSUE))
HIDDEN = obj(checks=many(obj(id=TEXT, person=TEXT, goal=TEXT, passes_when=TEXT), 4, 16))
HIDDEN_RESULT = obj(results=many(obj(id=TEXT, passed=YES, seen=TEXT)))
CHOICE = obj(winner={"enum": ["A", "B", "C"]}, why=TEXT, borrow=many(TEXT, 0, 5))
SECURITY = obj(tried=many(TEXT), issues=many(ISSUE))
DONE = obj(done=TEXT, needs=many(TEXT), not_working=many(TEXT))
LESSONS = obj(lessons=many(obj(text=TEXT, only_this_kind=YES), 0, 3),
              used=many(obj(id=TEXT, verdict={"enum": ["helped", "hurt", "no difference"]})))

HEARD = obj(reply=TEXT, promises=many(TEXT, 3, 40), look=TEXT, to_change=many(obj(title=TEXT, where=TEXT, expected=TEXT)))
MAKERS = ("lead", "builder", "designer")

CONTRACT = """Keep a file `factory.json` at the top of the project with these commands, each run from the top folder in the sandbox:
{"setup": installs everything, "check": quick checks (types, lint, and fast tests; under a minute), "full": every test and
the production build, "start": serves the PRODUCTION build in the foreground on $PORT, or null when it is not a served
product, "path": the first page, "use": for a tool, how a person runs it from the project folder, else null}.
All of them must work from a clean copy after `setup`. Tests must not need a browser: use the browser tool for looking."""


class Line:
    def __init__(self, folder: Path, log=print, purpose: str = "projects"):
        self.folder = folder
        self.info = config.read_json(folder / "run.json", {})
        self.out = Path(self.info["out"])
        self.request = self.info["request"]
        self.setup = self.info["setup"]
        self.log = self._logger(log)
        self.team = Team(Meter(purpose, self.info["id"]), self.setup, self.log, folder / "sessions")
        self.db: shop.Database | None = None
        self.env: dict = {}
        self.issue_lock = threading.RLock()
        self.ears: threading.Thread | None = None
        self.closing = threading.Event()
        self.gallery = 0
        self.going_on = (folder / "steps/plan.json").exists()

    def _logger(self, show):
        def log(text: str, level: str = "info") -> None:
            line = f"{time.strftime('%H:%M')}  {text}"
            with open(self.folder / "log.txt", "a") as out:
                out.write(line + "\n")
            with open(self.folder / "log.jsonl", "a") as out:
                out.write(json.dumps({"at": time.time(), "text": text, "level": level}) + "\n")
            show(line)
        return log

    def step(self, name: str, work):
        """Do this once. After a restart, the saved answer is used instead."""
        file = self.folder / "steps" / f"{name}.json"
        if file.exists():
            return json.loads(file.read_text())["answer"]
        answer = work()
        config.write_json(file, {"answer": answer})
        return answer

    # ---- listening to the owner ----

    def _messages(self) -> list[dict]:
        """What the owner said so far. Each message is a file of its own, so nothing is lost when both sides write."""
        found = [config.read_json(f, {}) for f in sorted((self.folder / "messages").glob("*.json"))]
        return [m for m in found if m.get("text")]

    def _answer(self, message: dict, **facts) -> None:
        message.update(facts)
        config.write_json(self.folder / "messages" / f"{message['id']}.json", message)

    def _listen(self) -> None:
        misses: dict[str, int] = {}
        while not self.closing.wait(1.5):
            message = {}
            try:
                self._pick_early()
                for message in self._messages():
                    if message["state"] in ("sent", "reading") and hasattr(self, "plan"):
                        self._hear(message)
            except KeyboardInterrupt:
                return
            except Exception as problem:   # listening must never stop the building
                name = message.get("id", "")
                misses[name] = misses.get(name, 0) + 1
                self.log(f"A message could not be handled yet: {str(problem)[:200]}", "warn")
                if name and misses[name] >= 3:   # never hold up the finish for it
                    self._answer(message, state="done", changes=[], reply="The team has your words and works by them, but no answer could be written.")
                self.closing.wait(20)

    def _pick_early(self) -> None:
        """The owner chose a version: stop making the others."""
        pick = config.read_json(self.folder / "pick.json", {}).get("winner")
        if pick and not (self.folder / "steps/choice.json").exists() and (self.folder / f"steps/version-{pick}.json").exists():
            for card in self.team.board.working():
                if card.label.startswith(("design ", "choose design")) and card.label != f"design {pick}" and not card.skipped:
                    card.skipped = True
                    self.team.end(card)

    def _hear(self, message: dict) -> None:
        if message["state"] == "sent":
            told = [c.label for c in self.team.board.working() if c.role in (*MAKERS, "critic") and c.say(
                f"The owner just said this about the product: <owner>{message['text']}</owner>\n"
                "Follow it now wherever it concerns your task. It overrides anything earlier. Then finish your task.")]
            self._answer(message, state="reading", told=told)
            self.log("You said: " + message["text"][:200])
        heard = self.team.ask("lead", f"""{self.brief()}
While the team is building, the owner said:
<owner>{message['text']}</owner>
What is happening now: {self.info.get('stage', 'planning')}. {'A working product exists already.' if self._built() else 'Nothing final is built yet.'}

- reply: answer the owner in one to three plain sentences: what the team will do about it, or the answer to their question.
  Promise only what this product can do, and say so honestly if something cannot be done.
- promises: the full list of what the product must do from now on. Copy every promise that still holds word for word, and
  change, add or drop only what the owner's words call for. For a plain question, copy the list unchanged.
- look: the look and feel from now on, changed only if they asked.
- to_change: what must change in the product as it is now, one item for each thing. Empty for a question{'' if self._built() else ', and empty now because nothing final is built yet'}.""",
                              self.folder / "desk", schema=HEARD, label="listening to you").data
        config.write_json(self.folder / "plan-now.json", {"promises": heard["promises"], "look": heard["look"]})
        self.plan.update(promises=heard["promises"], look=heard["look"])
        if self._built():
            self._add_issues([{"title": c["title"], "severity": "major", "where": c["where"], "steps": "Use the product there",
                               "expected": c["expected"], "actual": f"The owner asked for this: {message['text']}"}
                              for c in heard["to_change"]], f"owner-{message['id']}")
        self._answer(message, state="done", reply=heard["reply"], changes=[c["title"] for c in heard["to_change"]])

    def _built(self) -> bool:
        return (self.folder / "steps/base.json").exists()

    def _said(self) -> str:
        said = "\n".join(f"- {m['text']}" for m in self._messages())
        return f"\nTHE OWNER SAID SINCE THEN (later words win over everything above):\n<owner>\n{said}\n</owner>\n" if said else ""

    def _stage(self, name: str) -> None:
        self._note(stage=name)

    # ---- what every member of the team is told ----

    def brief(self) -> str:
        plan = self.plan
        lessons = "\n".join(f"- {l['text']}" for l in self.lessons) or "- none yet"
        return f"""THE REQUEST, word for word:
<request>
{self.request}
</request>

THE PRODUCT: {plan['name']} ({plan['kind']}, {plan['size']}). {plan['summary']}
For: {plan['person']}
Look and feel: {plan['look']}
It must do all of this:
{chr(10).join('- ' + p for p in plan['promises'])}

THE OWNER'S TASTE:
{memory.taste() or 'Not known yet. Use the design guide.'}

LESSONS FROM EARLIER PROJECTS:
{lessons}
{self._said()}"""

    def guides(self) -> str:
        return (config.REPO / "guides/design.md").read_text() + "\n" + \
            (config.REPO / f"kits/{self.plan['kind']}/guide.md").read_text()

    def people(self) -> str:
        """For those who use the product: what it promises, nothing about how it is made."""
        plan = self.plan
        return f"""You are using a finished product for the first time. You did not make it and owe its makers nothing.
What was asked for:
<request>
{self.request}
</request>
What it promises:
{chr(10).join('- ' + p for p in plan['promises'])}
The owner's taste:
{memory.taste() or 'Not known. Judge it as a demanding person with good taste would.'}
{self._said()}"""

    # ---- the stages ----

    def work(self) -> dict:
        began = self.info.setdefault("began", time.time())
        change = "ended" in self.info   # a finished product, and the owner wants something different
        self._note(status="building")
        gaps: list[str] = []
        self.ears = threading.Thread(target=self._listen, daemon=True)
        self.ears.start()
        if self.going_on and not change:
            self.log("Going on from the last save")
        try:
            self._stage("Plan")
            self._plan()
            if not change:
                self._stage("Prove")
                self._prove()
                self._stage("Build")
                self._base()
                self._build()
                self._stage("Critique")
                self._polish()
                self._stage("Finish")
                gaps = self._finish()
            gaps = self._last_words(gaps, change)
        except LimitReached as stop:
            self.log(f"{stop.why}. Stopping here with the best version.", "warn")
            if not (self.folder / "best.json").exists():
                self._note(status="stopped", why=stop.why)
                raise
            gaps = [f"It stopped early: {stop.why}."] + [i["title"] for i in self._open_issues()]
            self._use_best()
        finally:
            self.closing.set()
            if self.db:
                self.db.stop()
        if not change:
            self._learn()
        score = config.read_json(self.folder / "best.json", {}).get("score", 0)
        self._report(gaps, score, time.time() - began)
        self._note(status="done", stage="Done", score=score, gaps=gaps, ended=time.time())
        self._tidy()
        self.log(f"Finished: {self.out}" + (f" ({len(gaps)} known gaps, see REPORT.md)" if gaps else ""))
        return self.info

    def _last_words(self, gaps: list[str], change: bool) -> list[str]:
        """Before handing over, do everything the owner asked for that is not done yet."""
        turn = 0
        while True:
            while any(m["state"] in ("sent", "reading") for m in self._messages()) and self.ears.is_alive():
                time.sleep(1)
            waiting = [i for i in self._open_issues() if i["source"].startswith("owner")]
            if not waiting:
                break
            turn += 1
            self._stage("Changing what you asked for")
            self._fix(f"owner-{time.strftime('%H%M%S')}")
        if turn or change:
            self._stage("Finish")
            passed = self._mend("your changes", full=True)
            shop.save(self.out, "Passes the full check" if passed else "After your changes")
            gaps = [g for g in gaps if g != "The full check does not pass."] + ([] if passed else ["The full check does not pass."])
            gaps += [i["title"] for i in self._issues() if i["source"].startswith("owner") and i["state"] == "left"]
        return gaps

    def _note(self, **facts) -> None:
        self.info.update(facts)
        config.write_json(self.folder / "run.json", self.info)

    def _plan(self) -> None:
        def think():
            self.log("Planning")
            forced = self.info.get("kind")
            return self.team.ask("lead", f"""You lead the team. Decide everything about this product so nobody has to ask.
<request>
{self.request}
</request>
{'It must be a ' + forced + '.' if forced else ''}
The owner's taste:
{memory.taste() or 'Not known yet.'}

- name: a short, fitting name. kind: game, app (people sign in or data is stored on a server), website, or tool.
- size: small (one sitting for one good developer), medium (several separate parts), big (many separate parts). Do not
  inflate it, and never cut what was asked to make it smaller.
- promises: what a person can do or will notice, each one checkable by using the product. Cover everything asked for, plus
  what a person would be surprised to find missing. Nothing about code.
- look: one clear visual direction taken from the subject.
- riskiest: the one thing that decides whether this is good.
- versions: three really different designs of the main screen: another layout, look and way of using it, not three colour schemes.""",
                                 self.folder / "desk", schema=PLAN, label="plan").data
        self.plan = self.step("plan", think)
        self.plan.update(config.read_json(self.folder / "plan-now.json", {}))
        if self.info.get("size"):
            self.plan["size"] = self.info["size"]
        self.kit = json.loads((config.REPO / "kits/kits.json").read_text())[self.plan["kind"]]
        self.lessons = self.step("lessons", lambda: memory.recall(self.plan["kind"]))
        if not self.going_on:
            self.log(f"Plan: {self.plan['name']}, a {self.plan['size']} {self.plan['kind']}")
        self.hidden = self.step("hidden", self._write_hidden)
        if self.kit["starter"]:
            watch.marks.update(shop.PNPM)
            self.db = shop.Database(self.folder / "database")
            self.env = self.db.start()

    def _write_hidden(self) -> list[dict]:
        """Checks the builders never see, written before anything is built."""
        return self.team.ask("critic", self.people() + """
Before it is built, write the checks that decide whether it is really finished. Each is one realistic person with a goal,
done by using the product only. Include people who are new, careless, in a hurry, on a phone if it fits, and coming back
later. passes_when must be something anyone could see. Check only what was asked or what any person would expect.
4 checks for something small, up to 16 for something big.""", self.folder / "desk", schema=HIDDEN,
                             label="hidden checks").data["checks"]

    def _prove(self) -> None:
        """Three quick mockups, one choice. Only the chosen design is ever built."""
        count = max(1, min(3, self.setup["versions_to_prove"]))
        letters = "ABC"[:count]

        def draw(letter: str):
            idea = self.plan["versions"]["ABC".index(letter)]
            place = self.folder / "versions" / letter
            self.log(f"Drawing design {letter}: {idea['title']}")
            self.team.ask("designer", f"""{self.brief()}
{(config.REPO / 'guides/design.md').read_text()}

Draw one quick mockup so the best design can be chosen before anything is built: {idea['title']}. {idea['idea']}
Write one file, {place}/mockup.html, with its styles and any drawing inside it. No packages, no build, nothing from the internet.
Show the most important screen at its most telling moment, filled with believable example content, as good looking as the final
product. For a game that is the middle of play; for a command-line tool, a terminal showing a real use and its result.
A little movement is welcome. Controls need not work.
Be quick: write the file, look at it once at 1280 and once at 390 wide at http://localhost:{self.gallery}/{letter}/mockup.html
(files cannot be opened directly), fix the weakest thing, and stop. Three minutes is enough.""",
                          place, write=True, browse=[f"http://localhost:{self.gallery}"], label=f"design {letter}", hurry=4)
            return (place / "mockup.html").is_file()

        def attempt(letter: str):
            try:
                return self.step(f"version-{letter}", lambda: draw(letter))
            except Skipped:
                return False
            except SessionFailed as problem:
                self.log(f"Design {letter} failed: {problem}", "warn")
                return False

        def choose():
            folder = self.folder / "versions"
            folder.mkdir(exist_ok=True)
            with shop.serve(folder, "exec python3 -m http.server $PORT --bind 127.0.0.1") as url:
                self.gallery = int(url.rsplit(":", 1)[1])
                made = [l for l, ok in zip(letters, self._together(attempt, letters)) if ok]
                if not made:
                    raise RuntimeError("None of the designs could be drawn")
                if self._picked() in made:
                    return {"winner": self._picked(), "why": "the owner chose it", "borrow": []}
                if len(made) == 1:
                    return {"winner": made[0], "why": "the only one", "borrow": []}
                order = made[:]
                random.shuffle(order)   # so a place in the list gives no advantage
                pages = "\n".join(f"{l}: {url}/{l}/mockup.html" for l in order)
                self.log("Choosing the best design")
                try:
                    return self.team.ask("critic", self.people() + f"""
Nothing is built yet. These are mockups of different designs for its main screen. Look at each at 1280 and 390 wide, then choose
the one to build: the clearest, most fitting and most special, not the busiest. Two minutes is enough.
{pages}
borrow: good points of the others worth taking.""", self.folder / "desk/choose", schema=self._choice(made),
                                         browse=[url], label="choose design", hurry=3).data
                except Skipped:
                    return {"winner": self._picked(), "why": "the owner chose it", "borrow": []}

        self.choice = self.step("choice", choose)
        if not (self.folder / "steps/base.json").exists() and not self.going_on:
            self.log(f"Building design {self.choice['winner']}: {self.choice['why'][:200]}")

    def _picked(self) -> str:
        return config.read_json(self.folder / "pick.json", {}).get("winner", "")

    def _play_test(self) -> str:
        """A picture cannot show whether a game is fun, so its core is built very small and played first."""
        def make():
            self.log("Making a tiny playable test of the chosen design")
            plan = self.plan
            self.team.ask("designer", f"""{self.guides()}

This will become {plan['name']}: {plan['summary']}
Its look: {plan['look']}
What decides whether it is good: {plan['riskiest']}
The owner's taste: {memory.taste() or 'not known yet'}
{self._said()}
Others build the full game later. You make only a quick test of its core action, so someone can feel whether it is fun before the
rest is built: one scene, one minute of play, in the look of docs/chosen-version/mockup.html. No title screen, menus, saving, levels
or settings. Aim for about 400 new lines. The rules go in their own file, because they are kept; the rest may be thrown away.
{CONTRACT}
Play it once with the browser tool, tune how it feels, and hand it over.""", self.out, schema=DONE,
                          write=True, shell=True, browse=[], label="playable test", hurry=5)
            shop.save(self.out, "Playable test")
            return True

        self.step("play-test-made", make)   # saved on its own, so a restart does not make it again
        snap = self._snapshot("play-test")
        try:
            return self._use("critic", self.people() + """
This is a tiny test of the core action only; menus, levels and extras come later. Play it for a minute or two. Is the action itself
fun, clear and fair? Say what to keep and the few changes that would make it feel much better.""", snap,
                             obj(fun=WHOLE, keep=TEXT, change=TEXT), "play the test", hurry=3)["change"]
        except RuntimeError as problem:
            return f"It did not start: {str(problem)[-600:]}"
        finally:
            shutil.rmtree(snap, ignore_errors=True)

    @staticmethod
    def _choice(letters: list[str]) -> dict:
        schema = json.loads(json.dumps(CHOICE))
        schema["properties"]["winner"]["enum"] = sorted(letters)
        return schema

    def _base(self) -> None:
        winner = self.folder / "versions" / self.choice["winner"]

        def lay():
            self.log("Building it" if self.plan["size"] == "small" else "The lead is building the shared base")
            if self.kit["starter"]:
                if not (self.out / "AGENTS.md").exists():
                    shutil.copytree(config.REPO / "kits/app/starter", self.out, dirs_exist_ok=True)
                self._fill_starter()
            elif self.kit["frame"] and not (self.out / "package.json").exists():
                for frame in self.kit["frame"]:
                    shutil.copytree(config.REPO / f"kits/{frame}/starter", self.out, dirs_exist_ok=True,
                                    ignore=shutil.ignore_patterns("node_modules", "dist"))
            shop.start_history(self.out)
            chosen = self.out / "docs/chosen-version"
            chosen.mkdir(parents=True, exist_ok=True)
            shutil.copy2(winner / "mockup.html", chosen / "mockup.html")
            shop.save(self.out, "Chosen design")
            if self.plan["size"] == "small":
                return self._alone()
            played = self.step("play-test", self._play_test) if self.plan["kind"] == "game" else ""
            most = self.setup["builders"][self.plan["size"]]
            answer = self.team.ask("lead", f"""{self.brief()}
{self.guides()}

You lead the team. This design was chosen: {self.choice['why']}
Good points to take from the others: {'; '.join(self.choice['borrow']) or 'none'}
Its mockup is docs/chosen-version/mockup.html. Open it and make the real product look at least that good. Delete that folder when done.
{'The production starter is in this folder. Build inside it.' if self.kit['starter'] else ''}
{'A tiny playable test of the core is in this folder. Someone who played it said: ' + played if played else ''}

First build the shared base yourself: structure, theme and shared pieces, data shapes, navigation, and one path through
the product that really works. Replace anything from the test that would not last.
{CONTRACT}
`setup`, `check` and `start` must pass when you finish.
{'factory.json is already right for this starter. Change it only if you must.' if self.kit['starter'] else ''}

Then divide what is left among up to {most} builder{'s who work at the same time' if most > 1 else ''}.
- waves: groups of parts. Parts in one wave are built side by side and must not depend on each other. A later wave may use
  an earlier one. Use as few waves and parts as the work needs. An empty list means you finished everything yourself.
- owns: the files or folders (like `src/shop/**`) only that part may change. No path may belong to two parts in one wave.
  Shared files stay yours; make them ready now, with places for the parts to plug in.
- work: all the promises this part must keep, in detail. contract: the exact functions, data and events it gives and gets.
- joins: every place where two parts meet, with the one part that owns it.
Together the parts must keep every promise.""", self.out, schema=PARTS, write=True, shell=True, browse=[],
                                   label="base").data
            self._mend("the shared base")
            shop.save(self.out, "Shared base")
            return self._untangle(answer, most)

        self.parts = self.step("base", lay)

    def _alone(self) -> dict:
        """Something small is made by one mind in one go. Splitting it only makes the same thing several times."""
        self.team.ask("lead", f"""{self.brief()}
{self.guides()}

Build this product yourself, completely. This design was chosen: {self.choice['why']}
Good points to take from the others: {'; '.join(self.choice['borrow']) or 'none'}
Its mockup is docs/chosen-version/mockup.html. Open it and make the real product look at least that good. Delete that folder when done.
{'The project folder is set up and its checks pass. Build inside it.' if self.kit['starter'] or self.kit['frame'] else ''}

Work in this order:
1. What decides whether it is good: {self.plan['riskiest']} Make only that, use it, and change it until it is right.
2. Everything else that was promised.
3. Go through the promises one by one in the running product, on a desktop and a phone screen, and repair what falls short.
Then stop. A critic who has never seen it uses it next, so do not polish without end.
{CONTRACT}
`setup`, `check` and `start` must pass when you finish.""", self.out, schema=DONE, write=True, shell=True,
                      browse=[] if self.kit["served"] else None, label="building it")
        self._mend("building it")
        shop.save(self.out, "First complete version")
        return {"waves": [], "joins": [], "notes": ""}

    @staticmethod
    def _untangle(answer: dict, most: int) -> dict:
        """No two builders may own the same place, and no wave may be larger than the team."""
        waves = []
        for wave in answer["waves"]:
            groups: list[list[dict]] = []
            for part in wave:
                def clash(other):
                    a = [p.removeprefix("./").split("*")[0].rstrip("/") for p in part["owns"]]
                    b = [p.removeprefix("./").split("*")[0].rstrip("/") for p in other["owns"]]
                    return any(x == y or not x or not y or x.startswith(y + "/") or y.startswith(x + "/")
                               for x in a for y in b)
                for group in groups:
                    if len(group) < most and not any(clash(o) for o in group):
                        group.append(part)
                        break
                else:
                    groups.append([part])
            waves += groups
        return {**answer, "waves": waves}

    def _fill_starter(self) -> None:
        name = re.sub(r"[^a-z0-9]+", "_", self.plan["name"].lower()).strip("_")[:30] or "app"
        name = name if name[0].isalpha() else "app_" + name
        port = shop.free_port(pair=True)
        example = self.out / ".env.example"
        text = example.read_text()
        for key, value in {"PROJECT": name.replace("_", "-"), "DB_NAME": name, "API_PORT": str(port + 1),
                           "WEB_PORT": str(port)}.items():
            text = text.replace("{{" + key + "}}", value)
        example.write_text(text)
        url = self.env["DATABASE_URL"].rsplit("/", 1)[0] + "/" + name
        env = re.sub(r"^DATABASE_URL=.*$", lambda _: f"DATABASE_URL={url}", text, flags=re.M)
        env = env.replace("SESSION_SECRET=change-me", "SESSION_SECRET=" + __import__("secrets").token_hex(32))
        (self.out / ".env").write_text(env)
        (self.out / ".env").chmod(0o600)
        config.write_json(self.out / "factory.json", {
            "setup": "corepack pnpm install --prefer-offline", "check": "./verify --quick",
            "full": "scripts/production-check.sh", "start": "scripts/serve.sh", "path": "/", "use": None})

    def _facts(self, folder: Path) -> dict:
        facts = config.read_json(folder / "factory.json", {})
        return facts if isinstance(facts, dict) else {}

    def _mend(self, what: str, full: bool = False) -> bool:
        """Run the checks and have the lead repair what fails. A second failure gets a fresh mind and a new approach."""
        said = ""
        for turn in range(4):
            facts = self._facts(self.out)
            if not facts.get("check") or self.kit["served"] and not facts.get("start"):
                said = "factory.json is missing, or its commands are incomplete."
            else:
                ok, said = shop.run(self.out, facts.get("setup") or "true", 15, self.env)
                if ok:
                    ok, said = shop.check(self.out, facts["full" if full else "check"] or facts["check"],
                                          40 if full else 10, self.env)
                if ok:
                    return True
            if turn == 3:
                break
            self.log(f"Checks failed after {what}. Repairing ({turn + 1})", "warn")
            self.team.ask("lead", f"""{self.brief()}
After {what}, the {'full' if full else 'quick'} check in factory.json fails:
<output>
{said}
</output>
Find the real cause and fix it. Never weaken, skip or delete a check to make it pass.
{'Earlier repairs did not work. Do not repeat them: question the approach and take another one.' if turn else ''}
{CONTRACT}
Run the failing command until it passes.""", self.out, schema=DONE, write=True, shell=True, label="repair")
            shop.save(self.out, f"Repair after {what}")
        self.log(f"The checks still fail after {what}", "warn")
        return False

    def _build(self) -> None:
        waves = self.parts["waves"]
        with ThreadPoolExecutor(1) as side:
            critic = None
            for number, wave in enumerate(waves, 1):
                def assemble(number=number, wave=wave):
                    self.log(f"Building part {number} of {len(waves)}: " + ", ".join(p["title"] for p in wave))
                    reports = self._together(lambda part: self.step(f"part-{number}-{part['id']}",
                                                                    lambda: self._part(number, part)), wave)
                    self._join(number, wave, reports)
                    return True
                self.step(f"wave-{number}", assemble)
                if critic:
                    critic.result()
                    critic = None
                if self.kit["served"] and number < len(waves):   # look at this while the next parts are built
                    snap = self._snapshot(f"wave-{number}")
                    critic = side.submit(self._early_look, number, wave, snap)
            if critic:
                critic.result()

    def _part(self, number: int, part: dict) -> dict:
        place = self.folder / "parts" / f"{number}-{re.sub('[^a-zA-Z0-9-]', '-', part['id'])}"
        if not (place.exists() and self.team.unfinished(f"part {part['title']}", place)):
            shop.copy_project(self.out, place)   # otherwise a builder was cut off here, and goes on in its own copy
        joins = "\n".join(f"- {j['between']}: owned by {j['owner']}" for j in self.parts["joins"]) or "- none"
        answer = self.team.ask("builder", f"""{self.brief()}
{self.guides()}

You are building one part of this product: {part['title']} (id {part['id']}).
{part['work']}

Agreement with the other parts: {part['contract']}
Joins between parts:
{joins}
Notes from the lead: {self.parts['notes']}

You own only: {', '.join(part['owns'])}. Changes anywhere else are not kept. If you need one, put it in `needs`, exactly.
Others are building their parts right now, so rely on the agreement, not on their code.
Write quick tests for your rules. Look at your work with the browser tool if it shows anything, and improve it twice.
Run the `check` command in factory.json before you finish.""", place, schema=DONE, write=True, shell=True,
                               browse=[] if self.kit["served"] else None, label=f"part {part['title']}").data
        aside = self.folder / "leftovers" / f"{number}-{part['id']}"
        taken, left = shop.bring_back(place, self.out, part["owns"], aside)
        shutil.rmtree(place, ignore_errors=True)
        self.log(f"Part ready: {part['title']} ({len(taken)} files)")
        return {**answer, "id": part["id"], "left": left, "aside": str(aside) if left and aside.exists() else ""}

    def _join(self, number: int, wave: list[dict], reports: list[dict]) -> None:
        shop.save(self.out, "Parts: " + ", ".join(p["title"] for p in wave))
        asides = [Path(r["aside"]) for r in reports if r["aside"]]
        self.log("The lead is joining the parts")
        self.team.ask("lead", f"""{self.brief()}
You lead the team. These parts were just built side by side and put into this folder:
{json.dumps(reports, indent=1)}
What each was asked for: {json.dumps(wave)}
Joins and their owners: {json.dumps(self.parts['joins'])}

Join them into one product. Do what they need in shared files. Files they changed outside their own places are kept in the
`aside` folders: take what is right. Fix every mismatch between parts, and use the whole path that crosses them, with new
examples rather than the ones already in the tests. Make it look like one hand made it.
Run `setup` and `check` before you finish.""", self.out, schema=DONE, write=True, shell=True, read=asides,
                      browse=[] if self.kit["served"] else None, label="join")
        self._mend("joining the parts")
        shop.save(self.out, f"Joined part {number}")

    def _snapshot(self, name: str) -> Path:
        return shop.copy_project(self.out, self.folder / "looks" / name)

    def _early_look(self, number: int, wave: list[dict], snap: Path) -> None:
        def look():
            self.log("The critic is trying the new parts while building continues")
            return self._review(snap, "Only these parts are ready: " + ", ".join(p["title"] for p in wave) +
                                ". Report problems in them. What is not there yet is not a problem.")["issues"]
        try:
            found = self.step(f"early-{number}", look)
        except (SessionFailed, RuntimeError) as problem:
            self.log(f"The early look did not work: {str(problem)[:200]}", "warn")
            return
        finally:
            shutil.rmtree(snap, ignore_errors=True)
        self._add_issues(found, f"early-{number}")

    # ---- using the product ----

    def _served(self, folder: Path):
        facts = self._facts(folder)
        if not self.kit["served"]:
            return nullcontext("")
        env = {**self.env, "SERVE_DB": f"look_{folder.name.replace('-', '_')}_{random.randrange(10**6)}"} if self.kit["starter"] else self.env
        return shop.serve(folder, facts["start"], facts.get("path") or "/", env)

    def _where(self, folder: Path, url: str) -> str:
        facts = self._facts(folder)
        if url:
            return f"It is running at {url}{facts.get('path') or '/'} . Save screenshots and look at them. Resize to 390x844 for a phone."
        return (f"It is a tool in {folder}. How to run it: {facts.get('use')}\nUse it from your own folder. Do not read its code; "
                "its help and README are fine.")

    def _use(self, role: str, task: str, folder: Path, schema: dict, label: str, code: bool = False,
             hurry: float = 0) -> dict:
        """Let someone use the product. They see its code only when `code` is set (security)."""
        with self._served(folder) as url:
            desk = self.folder / "desk" / re.sub("[^a-z0-9]+", "-", label.lower())
            tool = not self.kit["served"]
            return self.team.ask(role, task + "\n\n" + self._where(folder, url), desk, schema=schema,
                                 shell=tool or code, write=tool or code, read=[folder] if tool or code else None,
                                 browse=[url] if url else None, label=label, hurry=hurry).data

    def _review(self, folder: Path, note: str = "") -> dict:
        return self._use("critic", self.people() + f"""
{self.kit['critic']}
{note}

Score from 0 to 10, where 5 is ordinary, 8 is good enough to pay for, and 10 is among the best you know:
works (does everything promised), looks (made for this subject, polished), ease (no confusion), delight (would you come back).
Look at the result with fresh, honest eyes. A dull or generic product is a major issue, even if everything works.
Issues: only what you saw yourself. blocker: a promise cannot be kept. major: a person would be stopped, misled or put off.
minor: small. Give steps anyone can repeat. Describe what you see, never the code.""", folder, REVIEW,
                         f"review {folder.name}")

    # ---- the list of issues ----

    def _issues(self) -> list[dict]:
        return config.read_json(self.folder / "issues.json", [])

    def _open_issues(self, serious: bool = True) -> list[dict]:
        return [i for i in self._issues() if i["state"] == "open" and (not serious or i["severity"] != "minor")]

    def _add_issues(self, found: list[dict], source: str) -> None:
        with self.issue_lock:
            issues = self._issues()
            if any(i["source"] == source for i in issues):
                return
            for item in found:
                issues.append({**item, "id": f"I{len(issues) + 1}", "state": "open", "tries": 0, "source": source})
            config.write_json(self.folder / "issues.json", issues)

    def _fix(self, turn: str) -> None:
        """Fix the open issues, then look again only at what was fixed."""
        serious = self._open_issues()
        small = [i for i in self._open_issues(False) if i["severity"] == "minor"]
        serious.sort(key=lambda i: not i["source"].startswith("owner"))   # what the owner asked for comes first
        batch = serious[:10] + small[:max(0, 8 - len(serious))]
        if not batch:
            return
        again = [i for i in batch if i["tries"]]
        self.log(f"Fixing {len(batch)} issues ({len(serious)} serious)")
        self.team.ask("lead", f"""{self.brief()}
{self.guides()}

People used the product and found these issues:
{json.dumps([{k: i[k] for k in ('id', 'title', 'severity', 'where', 'steps', 'expected', 'actual')} for i in batch], indent=1)}
{'These were fixed before and are still wrong: ' + ', '.join(i['id'] for i in again) + '. The earlier approach failed, so take a different one.' if again else ''}

Repeat each issue first, find its cause, and fix that for every place it affects. Add a quick test where one makes sense.
Keep everything else working. Then follow the steps again yourself{' with the browser tool' if self.kit['served'] else ''}.
Run `check` before you finish.""", self.out, schema=DONE, write=True, shell=True,
                      browse=[] if self.kit["served"] else None, label=f"fix {turn}")
        self._mend("fixing issues")
        shop.save(self.out, f"Fix: {batch[0]['title']}" + (f" and {len(batch) - 1} more" if len(batch) > 1 else ""))
        result = self._recheck(batch, turn)
        with self.issue_lock:
            issues = {i["id"]: i for i in self._issues()}
            answers = {r["id"]: r for r in result["results"]}
            for item in batch:
                mine = issues[item["id"]]
                mine["tries"] += 1
                if answers.get(item["id"], {}).get("fixed"):
                    mine["state"] = "fixed"
                elif mine["tries"] >= 4 or mine["severity"] == "minor":
                    mine["state"] = "left"
            config.write_json(self.folder / "issues.json", list(issues.values()))
        self._add_issues(result["new_issues"], f"recheck-{turn}")

    def _recheck(self, batch: list[dict], turn: str) -> dict:
        snap = self._snapshot(f"recheck-{turn}")
        # What a hidden check or the security tester found is judged by its symptom, like everything else.
        try:
            return self._use("critic", self.people() + f"""
These issues were reported before and may now be fixed. Follow the steps of each one, and answer for every id.
{json.dumps([{k: i[k] for k in ('id', 'title', 'steps', 'expected', 'actual')} for i in batch], indent=1)}
fixed is true only if you saw it work. new_issues: only blocker or major problems you ran into on the way that are not
listed above.""", snap, RECHECK, f"recheck {turn}", code=any(i["source"].startswith("security") for i in batch))
        except RuntimeError as problem:   # it does not start: nothing is fixed
            return {"results": [], "new_issues": [self._broken(problem)]}
        finally:
            shutil.rmtree(snap, ignore_errors=True)

    @staticmethod
    def _broken(problem: Exception) -> dict:
        return {"title": "The product does not start", "severity": "blocker", "where": "start", "steps": "Start it",
                "expected": "It starts", "actual": str(problem)[-1500:]}

    def _keep_best(self, score: float) -> None:
        serious = len(self._open_issues())
        best = config.read_json(self.folder / "best.json", None)
        if best is None or (serious, -score) <= (best["serious"], -best["score"]):
            config.write_json(self.folder / "best.json", {"commit": shop.save(self.out, "Best version so far"),
                                                          "serious": serious, "score": score})

    def _use_best(self) -> None:
        best = config.read_json(self.folder / "best.json", {})
        if best:
            shop.save(self.out, "Last work before going back to the best version")
            shop.git(self.out, "restore", f"--source={best['commit']}", "--staged", "--worktree", ".")
            shop.save(self.out, "Back to the best version")

    def _polish(self) -> None:
        """Use it, fix it, use it again, until it is good or stops getting better."""
        state = self.folder / "polish.json"
        now = config.read_json(state, {"round": 0, "stalled": 0, "best": -99.0, "done": False})
        while not now["done"]:
            now["round"] += 1
            name = f"round-{now['round']}"
            snap = self._snapshot(name)
            self.log(f"The critic is using the whole product (round {now['round']})")
            try:
                review = self.step(f"review-{name}", lambda: self._review(snap))
            except RuntimeError as problem:
                review = {"works": 0, "looks": 0, "ease": 0, "delight": 0, "issues": [self._broken(problem)], "summary": ""}
            finally:
                shutil.rmtree(snap, ignore_errors=True)
            self._add_issues(review["issues"], name)
            score = sum(review[k] for k in ("works", "looks", "ease", "delight")) / 4
            serious = len(self._open_issues())
            self.log(f"Score {score:.1f} of 10, {serious} serious issues")
            self._keep_best(score)
            good = not serious and score >= self.setup["good_score"]
            value = score - serious
            now["stalled"] = 0 if value > now["best"] + 0.25 else now["stalled"] + 1
            now["best"] = max(now["best"], value)
            if good or now["stalled"] >= 3:
                now["done"] = True
                if not good:
                    self.log("It has stopped getting better. Moving on with the best version.", "warn")
                    self._use_best()
            else:
                if not serious and not self._open_issues(False):   # nothing broken, just not good enough yet
                    self._add_issues([{"title": "Good is not good enough yet", "severity": "major", "where": "everywhere",
                                       "steps": "Use the product as a new person",
                                       "expected": f"At least {self.setup['good_score']} of 10",
                                       "actual": review["summary"]}], name + "-raise")
                for turn in "abc":
                    self._fix(f"{name}{turn}")
                    if not self._open_issues():
                        break
            config.write_json(state, now)

    def _finish(self) -> list[str]:
        """One full check: every test, the hidden people, and an attack. Then only what failed is looked at again."""
        self.log("Full check: all tests, hidden user checks" + (" and security" if self.kit["security"] else ""))
        def whole():
            fine = self._mend("the full check", full=True)
            return {"passed": fine, "commit": shop.save(self.out, "Passes the full check" if fine else "After the full check")}

        first = self.step("full-1", whole)
        passed = first["passed"]
        waiting = [h["id"] for h in self.hidden]
        for turn in range(1, 5):
            snap = self._snapshot(f"final-{turn}")
            begun = shop.save(self.out, "Checked version")

            def people():
                return self._hidden_people([h for h in self.hidden if h["id"] in waiting], snap, turn)

            def attack():
                return self._attack(snap) if self.kit["security"] and turn == 1 else []

            try:
                with ThreadPoolExecutor(2) as pool:
                    one = pool.submit(self.step, f"people-{turn}", people)
                    two = pool.submit(self.step, f"attack-{turn}", attack)
                    failed, holes = one.result(), two.result()
            except RuntimeError as problem:
                failed, holes = [], [self._broken(problem)]
            finally:
                shutil.rmtree(snap, ignore_errors=True)
            waiting = [f["id"] for f in failed]
            self._add_issues([f["issue"] for f in failed], f"people-{turn}")
            self._add_issues(holes, f"security-{turn}")
            self.log(f"Hidden checks failed: {len(failed)}. Security problems: {len([h for h in holes if h['severity'] != 'minor'])}")
            if not self._open_issues():
                break
            for again in "ab":
                self._fix(f"final-{turn}{again}")
                if not self._open_issues():
                    break
            if shop.save(self.out, "Final fixes") == begun:
                break
        if shop.save(self.out, "Last fixes") != first["commit"]:   # unchanged work is not checked twice
            passed = self._mend("the last fixes", full=True)
            shop.save(self.out, "Passes the full check" if passed else "After the last fixes")
        gaps = [f"{i['title']}: {i['actual'][:300]}" for i in self._issues()
                if i["severity"] != "minor" and i["state"] in ("open", "left")]
        gaps += [f"A final user check still fails: {h['goal']}" for h in self.hidden if h["id"] in waiting and not gaps]
        return gaps + ([] if passed else ["The full check does not pass."])

    def _hidden_people(self, checks: list[dict], snap: Path, turn: int) -> list[dict]:
        groups = [checks[i::3] for i in range(3) if checks[i::3]]

        def go(group):
            return self._use("critic", self.people() + f"""
Be each of these people, one at a time, and try to reach their goal using only the product:
{json.dumps(group, indent=1)}
passed is true only if you reached it and saw what passes_when describes. seen: what happened, step by step, in plain words,
without mentioning that this is a check.
If the owner's later words changed what a person here expects, judge by the owner's words.""", snap, HIDDEN_RESULT, f"people {turn}-{group[0]['id']}")["results"]
        answers = {r["id"]: r for results in self._together(go, groups) for r in results}
        failed = []
        for check in checks:
            answer = answers.get(check["id"], {"passed": False, "seen": "Nobody could try this."})
            if not answer["passed"]:
                failed.append({"id": check["id"], "issue": {
                    "title": f"A person could not: {check['goal']}"[:200], "severity": "major", "where": "",
                    "steps": answer["seen"], "expected": "They reach their goal", "actual": answer["seen"][-800:]}})
        return failed

    def _attack(self, snap: Path) -> list[dict]:
        self.log("The security tester is trying to break in")
        return self._use("security", f"""{self.brief()}
You test the security of this product, which belongs to the owner who asked for this test. Attack only the copy given below.
Its code is in {snap} and you may read it. Try what fits: seeing or changing another person's data, skipping sign-in, scripts
or commands in input, unsafe file paths, forged requests, secrets in code or responses, missing limits, leaking errors,
unsafe packages. Prove each problem by doing it. Report only what you proved, with its real effect on people, and what you
tried that held. blocker: private data, control or money at risk. major: likely harm. minor: hardening.""",
                         snap, SECURITY, "security", code=True)["issues"]

    # ---- the end ----

    def _learn(self) -> None:
        def think():
            issues = [{k: i[k] for k in ("title", "severity", "state", "tries", "source")} for i in self._issues()]
            log = (self.folder / "log.txt").read_text()[-6000:]
            return self.team.ask("helper", f"""A project just ended. Its log:
{log}
Its issues: {json.dumps(issues)[:12000]}
Lessons that were used: {json.dumps([{k: l[k] for k in ('id', 'text')} for l in self.lessons])}

Write at most 3 short lessons that would make the next, different project better or faster. Each must be a general instruction
backed by what happened here, at most 30 words. None is a fine answer. For each lesson that was used, say whether it helped.""",
                                 self.folder / "desk", schema=LESSONS, label="lessons").data
        try:
            found = self.step("learned", think)
            self.step("learned-saved", lambda: memory.learn(self.plan["kind"], found["lessons"], self.lessons,
                                                            {u["id"]: u["verdict"] for u in found["used"]}))
        except (SessionFailed, LimitReached):
            self.log("No lessons were saved this time")

    def _report(self, gaps: list[str], score: float, seconds: float) -> None:
        facts, plan = self._facts(self.out), self.plan
        used = self.team.meter.used().get("runs", {}).get(self.info["id"], 0)
        run = f"{facts.get('setup')}\n" + (f"PORT=3000 {facts.get('start')}" if facts.get("start") else str(facts.get("use")))
        lines = [f"# {plan['name']}", "", plan["summary"], "", "## Run it", "", "```sh", run, "```", ""]
        if facts.get("start"):
            lines += [f"Then open http://localhost:3000{facts.get('path') or '/'}", ""]
        if self.kit["starter"]:
            lines += ["It needs PostgreSQL 16: put your database address in `.env` as `DATABASE_URL`.", "",
                      "To put it online on a server with Docker: `WEB_ORIGIN=https://your-address ./launch.sh`. "
                      "`./launch.sh undo` goes back one version.", ""]
        lines += ["## What is missing", ""] + ([f"- {g}" for g in gaps] or ["Nothing the checks found."])
        lines += ["", "## How it was checked", "", f"- Critic's score: {score:.1f} of 10",
                  f"- Hidden user checks: {len(self.hidden)}", f"- Security test: {'yes' if self.kit['security'] else 'not needed'}",
                  f"- Time: {seconds / 3600:.1f} hours", f"- Share of the weekly plan: about {used:.0f}%", "",
                  "Made by Software Factory. AI made and checked this; have an expert look before you trust it with money, "
                  "health or legal matters.", ""]
        (self.out / "REPORT.md").write_text("\n".join(lines))
        shop.save(self.out, "Report")

    def _tidy(self) -> None:
        for name in ("versions", "parts", "looks"):   # the database stays: `factory open` uses it
            shutil.rmtree(self.folder / name, ignore_errors=True)

    def _together(self, work, items) -> list:
        items = list(items)
        if not items:
            return []
        with ThreadPoolExecutor(len(items)) as pool:
            return list(pool.map(work, items))
