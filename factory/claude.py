"""Runs one Claude Code session: sandboxed, watched, metered, and resumed when it stalls."""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import config
from .meter import LimitReached, Meter

REGISTRIES = ["registry.npmjs.org", "pypi.org", "files.pythonhosted.org"]
IDLE_SECONDS = 20 * 60


class SessionFailed(Exception):
    pass


class Skipped(SessionFailed):
    """The owner no longer needs this work."""


@dataclass
class Answer:
    text: str
    data: dict | None
    session: str


def clean_env(extra: dict | None = None) -> dict:
    """Only what tools need. API keys and tokens in the user's shell never reach a session or a product."""
    keep = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "TERM")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PATH"] = f"{config.TOOLS / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    env.setdefault("LANG", "en_US.UTF-8")
    cache = config.HOME / "cache"
    env.update(npm_config_cache=str(cache / "npm"), npm_config_store_dir=str(cache / "pnpm"),
               npm_config_audit="false", npm_config_fund="false", UV_CACHE_DIR=str(cache / "uv"),
               XDG_CACHE_HOME=str(cache / "xdg"), NEXT_TELEMETRY_DISABLED="1", CI="1",
               BASH_DEFAULT_TIMEOUT_MS="300000", BASH_MAX_TIMEOUT_MS="900000")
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
        if event.get("type") == "assistant":
            for part in event["message"]["content"]:
                if part.get("type") == "tool_use":
                    self.doing = plainly(part["name"], part.get("input") or {})
                    if part["name"] in ("Edit", "Write"):
                        name = Path(str(part["input"].get("file_path", ""))).name
                        self.files = [f for f in self.files if f != name][-7:] + [name]
        self.board.save()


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
            config.write_json(self.file, [{k: getattr(c, k) for k in ("role", "label", "began", "seen", "doing", "files",
                                                                       "ended", "ok")} for c in self.cards])


class Team:
    """Starts sessions for one run. Safe to use from several threads."""

    def __init__(self, meter: Meter, setup: dict, log, folder: Path):
        self.meter, self.setup, self.log, self.folder = meter, setup, log, folder
        self.stopping = threading.Event()
        self.live: set[subprocess.Popen] = set()
        self.board = Board(folder.parent / "live.json")

    def ask(self, role: str, task: str, cwd: Path, *, schema: dict | None = None, write: bool = False,
            shell: bool = False, read: list[Path] | None = None, browse: list[str] | None = None,
            web: bool = False, phone: bool = False, label: str = "",
            hurry: float = 0) -> Answer:
        cwd.mkdir(parents=True, exist_ok=True)
        resume, stalls, waits = "", 0, 0
        prompt = task
        self._local.session = ""
        while True:
            self._wait_for_room()
            try:
                return self._run(role, prompt, cwd.resolve(), schema, write, shell,
                                 [p.resolve() for p in read or []], browse, web, phone, resume, label, hurry)
            except Skipped:
                raise
            except LimitReached:
                waits += 1
                if waits > 20:
                    raise
                prompt, resume = self._continue(task)
            except SessionFailed as problem:
                stalls += 1
                self.log(f"{label or role}: {problem}. Restarting it ({stalls} of 4).", "warn")
                if stalls >= 4:
                    raise
                time.sleep(min(60, 5 * 3 ** (stalls - 1)))
                # Twice from where it stopped, then once with a fresh mind.
                prompt, resume = self._continue(task) if stalls < 3 else (task, "")

    def _continue(self, task: str) -> tuple[str, str]:
        session = getattr(self._local, "session", "")
        return ("You were interrupted. Check what is already done, then finish the task.", session) if session \
            else (task, "")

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
        with open(record, "w", buffering=1) as out:
            process = subprocess.Popen(command, cwd=cwd, env=clean_env(), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       start_new_session=True)
            self.live.add(process)
            card = self.board.join(process, role, label or role)
            lines: queue.Queue = queue.Queue()

            def pump():
                for line in process.stdout:
                    lines.put(line)
                lines.put(None)

            threading.Thread(target=pump, daemon=True).start()
            result, tail = None, ""
            try:
                card.say(prompt)
                while True:
                    if hurry and time.time() - card.began > hurry * 60:
                        hurry = 0
                        card.say("Time to wrap up. Finish what you are doing, make sure it works, and hand it over now.")
                    try:
                        line = lines.get(timeout=min(IDLE_SECONDS, 30) if hurry else IDLE_SECONDS)
                    except queue.Empty:
                        if hurry and time.time() - card.seen < IDLE_SECONDS:
                            continue
                        raise SessionFailed(f"no sign of life for {IDLE_SECONDS // 60} minutes")
                    if line is None:
                        break
                    out.write(line)
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        tail = (tail + line)[-600:]
                        continue
                    card.note(event)
                    if event.get("session_id"):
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
                card.close()
                process.stdout.close()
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
        return Answer(text, data, result.get("session_id", ""))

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
    if process.poll() is None:
        process.wait()
