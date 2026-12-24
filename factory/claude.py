"""Runs one Claude Code session: sandboxed, watched, metered, and resumed when it stalls."""
from __future__ import annotations

import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import config, watch
from .meter import LimitReached, Meter

REGISTRIES = ["registry.npmjs.org", "pypi.org", "files.pythonhosted.org"]
TICK = 10          # how often a working session is looked at
LAST_WORDS = 5    # after its answer, a session gets this long to close
NUDGE_MINUTES = 45


class SessionFailed(Exception):
    pass


class Skipped(SessionFailed):
    """The owner no longer needs this work."""


@dataclass
class Answer:
    text: str
    data: dict | None
    session: str
    usd: float = 0
    seconds: float = 0


def signature(text: str) -> str:
    """What a failure is about, without the numbers, times and paths that differ every time."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    text = re.sub(r"(/[\w.@+-]+)+/", "", text)
    text = re.sub(r"[0-9a-f]{8,}|\d+(\.\d+)?", "#", text)
    return " ".join(text.split())[-600:]


def clean_env(extra: dict | None = None) -> dict:
    """Only what tools need. API keys and tokens in the user's shell never reach a session or a product."""
    keep = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "TERM")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PATH"] = f"{config.TOOLS / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    env.setdefault("LANG", "en_US.UTF-8")
    cache = config.HOME / "cache"
    env.update(npm_config_cache=str(cache / "npm"),
               npm_config_audit="false", npm_config_fund="false", UV_CACHE_DIR=str(cache / "uv"),
               XDG_CACHE_HOME=str(cache / "xdg"), NEXT_TELEMETRY_DISABLED="1", CI="1",
               BASH_DEFAULT_TIMEOUT_MS="180000", BASH_MAX_TIMEOUT_MS="600000",
               CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1", MCP_TOOL_TIMEOUT="180000")
    env.update(watch.marks)
    env.update(extra or {})
    return env


def session_settings(cwd: Path, write: bool, shell: bool, read: list[Path]) -> dict:
    allow = ["Read(./**)", "ToolSearch"]
    if shell:
        allow.append("Bash")
    if write:
        allow.append(f"Edit(/{cwd}/**)")
    allow.append("mcp__browser")
    protected = [f"{cwd}/.git", f"{cwd}/.claude", f"{cwd}/.mcp.json"]
    return {
        "permissions": {
            "blockReadsOutsideWorkingDirectories": True,
            "additionalDirectories": [str(p) for p in read],
            "allow": allow + [f"Read(/{p}/**)" for p in read],
            "deny": [f"Edit(/{p}/**)" for p in protected[:2]] + [f"Edit(/{protected[2]})"]
                    + [f"Edit(/{p}/**)" for p in read]
                    + ["mcp__browser__browser_run_code_unsafe", "mcp__browser__browser_run_code",
                       "mcp__browser__browser_file_upload"],
        },
        "sandbox": {
            "enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowLocalBinding": True, "allowedDomains": REGISTRIES},
            "filesystem": {"allowWrite": [str(config.HOME / "cache")],
                           "denyWrite": protected + [str(p) for p in read] + ([] if write else [str(cwd)]),
                           "allowRead": [str(config.TOOLS), str(config.HOME / "cache")] + [str(p) for p in read]},
        },
    }


def browser_config(cwd: Path, urls: list[str], phone: bool = False) -> dict:
    args = [str(config.TOOLS / "node_modules/@playwright/mcp/cli.js"), "--headless", "--isolated",
            "--browser", "chromium", "--output-dir", str(cwd / "shots"),
            "--viewport-size", "390x844" if phone else "1280x800"]
    if urls:
        args += ["--allowed-origins", ";".join(urls)]
    return {"mcpServers": {"browser": {"command": shutil.which("node") or "node", "args": args}}}


def plainly(tool: str, given: dict) -> str:
    """Say what a tool call does in words anyone can read."""
    name = Path(str(given.get("file_path") or given.get("path") or "")).name
    if tool.startswith("mcp__browser__"):
        what = tool.removeprefix("mcp__browser__browser_")
        return {"navigate": "Opening the product in a browser", "take_screenshot": "Taking a picture of the screen",
                "click": "Clicking in the product", "type": "Typing in the product", "press_key": "Pressing keys in the product",
                "resize": "Changing the screen size", "fill_form": "Filling in a form"}.get(what, "Trying the product in a browser")
    return {"Bash": str(given.get("description") or "Running a command"), "Edit": f"Changing {name}", "Write": f"Writing {name}",
            "Read": f"Looking at {name}", "WebSearch": "Searching the web", "WebFetch": "Reading a web page",
            "StructuredOutput": "Handing over the result"}.get(tool, "Working")[:140]


class Card:
    """One member at work: what they are doing now, and a way to speak to them."""

    def __init__(self, board: "Board", process: subprocess.Popen, role: str, label: str):
        self.board, self.process, self.role, self.label = board, process, role, label
        self.began = self.seen = time.time()
        self.doing, self.files, self.skipped, self.ended, self.ok = "Getting started", [], False, None, None
        self.tools: dict[str, tuple[str, float]] = {}   # what it is waiting for, and since when
        self.since = self.began
        self.last, self.same = "", 0
        self.failures: dict[str, int] = {}
        self.hopeless = ""
        self.lock = threading.Lock()

    def say(self, text: str) -> bool:
        with self.lock:
            try:
                self.process.stdin.write(json.dumps({"type": "user", "message": {
                    "role": "user", "content": [{"type": "text", "text": text}]}}) + "\n")
                self.process.stdin.flush()
                return True
            except (ValueError, OSError):   # it has already finished
                return False

    def close(self) -> None:
        with self.lock:
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def note(self, event: dict) -> None:
        self.seen = time.time()
        message = event.get("message")   # some events carry plain text here
        content = message.get("content") if isinstance(message, dict) else None
        if event.get("type") == "user" and isinstance(content, list):
            for part in content:
                if part.get("type") == "tool_result":
                    self.tools.pop(part.get("tool_use_id"), None)
                    if part.get("is_error"):
                        self._failed(str(part.get("content")))
        if event.get("type") == "assistant" and isinstance(content, list):
            for part in content:
                if part.get("type") == "tool_use":
                    if not event.get("parent_tool_use_id"):
                        self.tools[part["id"]] = (part["name"], time.monotonic())
                    now = part["name"] + json.dumps(part.get("input"), sort_keys=True)
                    self.same = self.same + 1 if now == self.last else 1
                    self.last, self.since = now, time.time()
                    if self.same % 5 == 0:
                        self.say("You have now done exactly the same thing five times in a row. If you are waiting for something, "
                                 "stop waiting: find out why it is not there, or go another way.")
                    self.doing = plainly(part["name"], part.get("input") or {})
                    if part["name"] in ("Edit", "Write"):
                        name = Path(str(part["input"].get("file_path", ""))).name
                        self.files = [f for f in self.files if f != name][-7:] + [name]
        self.board.save()


    def _failed(self, text: str) -> None:
        """The same error again and again means the approach is wrong, not that it needs one more try."""
        what = signature(text)
        if len(what) < 40:   # such as "nothing found": not a failure worth counting
            return
        self.failures[what] = count = self.failures.get(what, 0) + 1
        if count == 3:
            self.say("You have now met the same error three times. Your approach does not work. Stop, find the real cause, and take a "
                     "clearly different way.")
        elif count >= 7:
            self.hopeless = text[-200:]


class Board:
    """Who is working on what, saved for the dashboard."""

    def __init__(self, file: Path):
        self.file, self.cards, self.lock, self.saved = file, [], threading.Lock(), 0.0

    def join(self, process, role: str, label: str) -> Card:
        card = Card(self, process, role, label)
        with self.lock:
            self.cards = self.cards[-60:] + [card]
        self.save(True)
        return card

    def leave(self, card: Card, ok: bool) -> None:
        card.ended, card.ok = time.time(), ok
        self.save(True)

    def working(self) -> list[Card]:
        with self.lock:
            return [c for c in self.cards if not c.ended]

    def save(self, now: bool = False) -> None:
        with self.lock:
            if not now and time.time() - self.saved < 1:
                return
            self.saved = time.time()
            config.write_json(self.file, [{k: getattr(c, k) for k in ("role", "label", "began", "seen", "since", "doing", "files",
                                                                       "ended", "ok")} for c in self.cards])


def online() -> bool:
    try:
        socket.create_connection(("api.anthropic.com", 443), timeout=5).close()
        return True
    except OSError:
        return False


class Team:
    """Starts sessions for one run. Safe to use from several threads."""

    def __init__(self, meter: Meter, setup: dict, log, folder: Path):
        self.meter, self.setup, self.log, self.folder = meter, setup, log, folder
        self.stopping = threading.Event()
        self.live: set[subprocess.Popen] = set()
        self.board = Board(folder.parent / "live.json")
        watch.install(config.TOOLS / "bin")
        self.asks, self.product = folder.parent / "asks", None   # Line sets `product` to its folder
        self.open_file, self.open_lock = folder.parent / "open.json", threading.Lock()

    def ask(self, role: str, task: str, cwd: Path, *, schema: dict | None = None, write: bool = False,
            shell: bool = False, read: list[Path] | None = None, browse: list[str] | None = None,
            web: bool = False, phone: bool = False, label: str = "",
            hurry: float = 0, after: str = "", fresh: str = "") -> Answer:
        """`after` is an earlier conversation to go on in. `fresh` is the full task, for when a new mind has to take over."""
        cwd.mkdir(parents=True, exist_ok=True)
        stalls, waits, seen = 0, 0, ""
        whole = fresh or task
        ask = {"role": role, "label": label or role, "task": whole, "schema": schema, "write": write, "shell": shell, "browse": browse,
               "inside": bool(self.product and cwd.resolve() == self.product.resolve()), "commit": self._commit()}
        self._local.name, self._local.session = label or role, self.unfinished(label or role, cwd)
        prompt, resume = self._continue(task)   # a pause or a crash does not make it start again
        if not resume:
            prompt, resume = (task, after) if after else (whole, "")
        while True:
            self._wait_for_room()
            try:
                answer = self._run(role, prompt, cwd.resolve(), schema, write, shell,
                                   [p.resolve() for p in read or []], browse, web, phone, resume, label, hurry)
                self._keep(cwd, "")
                config.write_json(self.asks / f"{time.time():.3f}-{uuid.uuid4().hex[:6]}.json", {**ask, "usd": answer.usd, "answer": answer.data or answer.text})
                return answer
            except Skipped:
                self._keep(cwd, "")
                raise
            except LimitReached:
                waits += 1
                if waits > 20:
                    raise
                prompt, resume = self._continue(task)
            except SessionFailed as problem:
                if resume and "No conversation found" in str(problem):
                    prompt, resume = whole, ""
                    continue
                if self._outside(str(problem), label or role):
                    prompt, resume = self._continue(task)
                    continue
                stalls += 1
                again, seen = signature(str(problem)) == seen, signature(str(problem))
                if stalls >= 3:
                    self.log(f"{label or role}: {problem}. Giving up on this.", "warn")
                    self._keep(cwd, "")
                    raise
                self.log(f"{label or role}: {problem}. Restarting it.", "warn")
                time.sleep(5 * stalls)
                # Once from where it stopped. The same problem again needs a fresh mind.
                prompt, resume = (whole, "") if again or "same error" in str(problem) else self._continue(task)

    def _commit(self) -> str:
        """The saved version this work starts from, so that one step can be done again later."""
        if not self.product or not (self.product / ".git").exists():
            return ""
        done = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.product, capture_output=True, text=True, timeout=30)
        return done.stdout.strip() if not done.returncode else ""

    def _outside(self, problem: str, name: str) -> bool:
        """The computer slept or the internet was gone. That is nobody's failure: wait it out and go on."""
        if "went to sleep" in problem:
            self.log(f"{name}: the computer was asleep. Going on.")
        elif online():
            return False
        else:
            self.log("There is no internet. The factory goes on as soon as it is back.", "warn")
        while not online():
            if self.stopping.is_set():
                raise KeyboardInterrupt
            watch.beat()
            time.sleep(10)
        return True

    def _continue(self, task: str) -> tuple[str, str]:
        session = getattr(self._local, "session", "")
        return (f"You were interrupted. Check what is already done, then finish the task. This is the task as it stands now:\n\n{task}",
                session) if session else (task, "")

    def unfinished(self, name: str, cwd: Path) -> str:
        """The conversation that was cut off in the middle of this work, if there is one."""
        return config.read_json(self.open_file, {}).get(f"{name} | {cwd.resolve()}", "")

    def _keep(self, cwd: Path, session: str) -> None:
        with self.open_lock:
            open_now, key = config.read_json(self.open_file, {}), f"{self._local.name} | {cwd.resolve()}"
            if open_now.get(key, "") != session:
                open_now[key] = session
                config.write_json(self.open_file, {k: v for k, v in open_now.items() if v})

    _local = threading.local()

    def _wait_for_room(self) -> None:
        while True:
            if self.stopping.is_set():
                raise KeyboardInterrupt
            try:
                return self.meter.check()
            except LimitReached as stop:
                if stop.until is None or config.limits()["at_limit"] == "stop" or stop.scope == "upgrades":
                    raise
                when = time.strftime("%a %d %b %H:%M", time.localtime(stop.until))
                self.log(f"{stop.why}. Waiting until {when}, then continuing.", "warn")
                # Look again every few minutes: the user may raise the limit meanwhile.
                while time.time() < stop.until + 30 and not self.stopping.is_set():
                    watch.beat()
                    time.sleep(min(300, max(5, stop.until + 30 - time.time())))
                    try:
                        return self.meter.check()
                    except LimitReached as again:
                        stop = again
                        if stop.until is None:
                            raise

    def _run(self, role, prompt, cwd, schema, write, shell, read, browse, web, phone, resume, label, hurry=0) -> Answer:
        self._local.session = resume
        tools = ["Read", "Glob", "Grep"] + (["Edit", "Write"] if write else []) + (["Bash"] if shell else [])
        settings = session_settings(cwd, write, shell, read)
        if web:
            tools += ["WebSearch", "WebFetch"]
            settings["permissions"]["allow"] += ["WebSearch", "WebFetch"]
        if browse is not None:
            tools.append("ToolSearch")
        with tempfile.TemporaryDirectory(prefix="factory-") as tmp:
            conf, mcp = Path(tmp, "settings.json"), Path(tmp, "mcp.json")
            conf.write_text(json.dumps(settings))
            mcp.write_text(json.dumps(browser_config(cwd, browse, phone) if browse is not None else {"mcpServers": {}}))
            extra = self.setup["extra"].get(role, "")
            command = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                       "--include-partial-messages",
                       "--model", self.setup["models"][role], "--effort", self.setup["effort"][role],
                       "--settings", str(conf), "--setting-sources", "", "--mcp-config", str(mcp),
                       "--strict-mcp-config", "--permission-mode", "dontAsk", "--tools", ",".join(tools)]
            rules = (config.REPO / "guides/team.md").read_text() + ("\n" + extra if extra else "")
            command += ["--append-system-prompt", rules]
            if schema:
                command += ["--json-schema", json.dumps(schema)]
            if resume:
                command += ["--resume", resume]
            return self._watch(command, prompt, cwd, role, schema, label, hurry)

    def _watch(self, command, prompt, cwd, role, schema, label, hurry=0) -> Answer:
        self.folder.mkdir(parents=True, exist_ok=True)
        name = "".join(c if c.isalnum() else "-" for c in (label or role).lower())[:50]
        record = self.folder / f"{time.strftime('%m%d-%H%M%S')}-{name}-{threading.get_ident() % 10000}.jsonl"
        job = secrets.token_hex(12)
        with open(record, "w", buffering=1) as out:
            process = subprocess.Popen(command, cwd=cwd, env=clean_env({"FACTORY_JOB": job}), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       start_new_session=True)
            self.live.add(process)
            card = self.board.join(process, role, label or role)
            lines: queue.Queue = queue.Queue()

            def pump():
                with process.stdout:
                    for line in process.stdout:
                        lines.put(line)
                lines.put(None)

            threading.Thread(target=pump, daemon=True).start()
            result, tail = None, ""
            try:
                card.say(prompt)
                heard, effort = time.monotonic(), watch.Effort()
                nudge = time.monotonic() + 60 * (hurry or NUDGE_MINUTES)
                while True:
                    watch.beat()
                    if time.monotonic() > nudge and result is None:
                        nudge += 60 * (hurry or NUDGE_MINUTES)
                        card.say("Time to wrap up. Finish what you are doing, make sure it works, and hand it over now." if hurry else
                                 "You have worked on this for a while. If you are waiting for something or going round in circles, stop "
                                 "that and take another way. Otherwise carry on.")
                    try:
                        line = lines.get(timeout=TICK if result is None else min(TICK, LAST_WORDS))
                    except queue.Empty:
                        quiet = time.monotonic() - heard
                        if result is not None and quiet > LAST_WORDS:
                            break   # the answer is in; whatever it left running is not worth waiting for
                        self._look(card, label or role, quiet, effort)
                        continue
                    if line is None:
                        break
                    heard = time.monotonic()
                    if line.startswith('{"type":"stream_event"'):   # thinking or writing: a sign of life, nothing more
                        card.seen = time.time()
                        continue
                    out.write(line)
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        tail = (tail + line)[-600:]
                        continue
                    card.note(event)
                    if card.hopeless:
                        raise SessionFailed(f"it kept meeting the same error: {card.hopeless}")
                    effort.restart()
                    if event.get("session_id"):
                        if event.get("type") == "assistant":   # only now is there something to go on with
                            self._keep(cwd, event["session_id"])
                        self._local.session = event["session_id"]
                    if event.get("type") == "rate_limit_event":
                        self.meter.report(event.get("rate_limit_info") or {})
                        self.meter.check()
                    if event.get("type") == "result":
                        result = event
                        card.close()   # it answered; nothing more to say to it
            except BrokenPipeError:
                pass
            finally:
                kill_group(process)
                watch.sweep("FACTORY_JOB", job)   # servers and helpers that had detached themselves
                card.close()
                self.live.discard(process)
                self.board.leave(card, result is not None and not result.get("is_error"))
        if self.stopping.is_set():
            raise KeyboardInterrupt
        if card.skipped:
            raise Skipped("no longer needed")
        if result is None:
            raise SessionFailed(f"it ended without an answer {tail.strip()[-300:]}".strip())
        self.meter.add_cost(float(result.get("total_cost_usd") or 0))
        text = str(result.get("result") or "")
        if result.get("is_error"):
            self.meter.check()
            if "limit" in text.lower() and ("reset" in text.lower() or "usage" in text.lower()):
                self.meter.blocked_until = time.time() + 1800
                raise LimitReached(text[:200], self.meter.blocked_until, "plan")
            raise SessionFailed(text[:300] or result.get("subtype", "unknown error"))
        data = result.get("structured_output")
        if schema and data is None:
            raise SessionFailed("it gave no structured answer")
        return Answer(text, data, result.get("session_id", ""), float(result.get("total_cost_usd") or 0), time.time() - card.began)

    def _look(self, card: Card, name: str, quiet: float, effort: "watch.Effort") -> None:
        """Nothing was heard for a moment. Is it working, or stuck?"""
        waiting = list(card.tools.values())
        if any(tool == "Bash" for tool, _ in waiting):
            programs = watch.table()
            commands = {p for p, (parent, _, text) in programs.items()
                        if parent == card.process.pid and "playwright/mcp" not in text}
            busy = commands | {c for p in commands for c in watch.below(p, programs)}
            if commands and effort.quiet_for(busy, programs) > watch.STUCK:
                self.log(f"{name}: a command did nothing for {watch.STUCK / 60:g} minutes, so it was stopped: {card.doing}", "warn")
                card.say(f"The command that was running did nothing at all for {watch.STUCK / 60:g} minutes, so the factory stopped it. Do "
                         "not run it the same way again. To start a server use start-app, which never waits.")
                watch.end(busy)
                effort.restart()
            if commands:
                return
        limit = watch.TOOL_SILENT if waiting else watch.SILENT
        if quiet > limit:
            raise SessionFailed(f"no sign of life for {limit / 60:g} minutes")

    @staticmethod
    def end(card: Card) -> None:
        kill_group(card.process)

    def stop(self) -> None:
        self.stopping.set()
        for process in list(self.live):
            kill_group(process)


def kill_group(process: subprocess.Popen) -> None:
    """End a process this factory started, with everything it started."""
    for sig, patience in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        try:
            process.wait(patience)
        except subprocess.TimeoutExpired:
            continue
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        pass   # the system itself is holding on to it; never wait for that
