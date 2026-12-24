"""The live dashboard: see what the team is doing, try the product, and tell the team what you think.

It listens only on this computer. Changing anything needs a key that only the dashboard page holds, so another web page, or a
product the factory made, cannot give orders."""
from __future__ import annotations

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from . import config, shop, watch
from .meter import Meter

PORT = 4747
RUNS = config.HOME / "runs"
PAGE = Path(__file__).with_name("dashboard.html")
STAGES = ["Plan", "Prove", "Build", "Critique", "Finish"]


def folder_of(name: str) -> Path | None:
    folder = RUNS / name
    return folder if re.fullmatch(r"[a-z0-9-]+", name) and (folder / "run.json").is_file() else None


def alive(folder: Path) -> int:
    """The process building this project, or 0."""
    try:
        pid = int((folder / "pid").read_text())
        command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        return pid if "factory" in command else 0
    except (OSError, ValueError):
        return 0


def pictures(folder: Path, out: Path) -> list[dict]:
    found = []
    for place in [*folder.glob("desk/*/shots"), *folder.glob("versions/*/shots"), *folder.glob("parts/*/shots"), out / "shots",
                  folder / "desk/shots"]:
        for file in place.glob("*.*"):
            if file.suffix in (".png", ".jpeg", ".jpg") and file.is_file():
                found.append((file.stat().st_mtime, file, place.parent.name))
    found.sort(reverse=True)
    return [{"at": at, "by": by.replace("-", " "), "src": f"/shot?run={folder.name}&file={quote(str(file))}"}
            for at, file, by in found[:12]]


def changes(out: Path) -> list[dict]:
    if not (out / ".git").exists():
        return []
    done = subprocess.run([*shop.GIT, "log", "-25", "--format=%x1e%ct%x1f%s", "--shortstat"], cwd=out, capture_output=True, text=True)
    items = []
    for block in done.stdout.split("\x1e")[1:]:
        head, _, rest = block.partition("\n")
        at, _, text = head.partition("\x1f")
        files = re.search(r"(\d+) files? changed", rest)
        items.append({"at": int(at), "text": text, "files": int(files[1]) if files else 0})
    return items


def problems(folder: Path, info: dict, live: list[dict], running: bool, log: list[dict]) -> list[str]:
    """What the owner should know is going wrong right now, in plain words."""
    found = []
    if not running and info["status"] in ("building", "waiting", "stopped"):
        found.append(info.get("why") or "It is paused. Press Continue to go on.")
    for card in live:
        if running and not card["ended"] and time.time() - card["seen"] > 300:
            found.append(f"{card['label'].capitalize()} has been quiet for {int((time.time() - card['seen']) / 60)} minutes. "
                         "It is restarted by itself if it stays silent.")
    found += ["Given up, and listed as missing: " + g["text"] for g in config.read_json(folder / "gaps.json", [])][-4:]
    since = info.get("began", 0)
    found += [e["text"] for e in log if e["level"] == "warn" and e["at"] > max(since, time.time() - 1800)][-3:]
    return found


def lines(file: Path) -> list[dict]:
    try:
        return [json.loads(l) for l in file.read_text().splitlines()[-200:]]
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def view(folder: Path) -> dict:
    info = config.read_json(folder / "run.json", {})
    out, running = Path(info["out"]), bool(alive(folder))
    step = lambda name: config.read_json(folder / f"steps/{name}.json", {}).get("answer")
    plan = step("plan") or {}
    plan.update(config.read_json(folder / "plan-now.json", {}))
    live, log = config.read_json(folder / "live.json", []), lines(folder / "log.jsonl")
    choice, designs = step("choice"), []
    for letter, idea in zip("ABC", plan.get("versions", [])):
        ready = (folder / f"versions/{letter}/mockup.html").exists() and step(f"version-{letter}")
        designs.append({"letter": letter, "title": idea["title"], "idea": idea["idea"], "ready": bool(ready),
                        "chosen": bool(choice) and choice["winner"] == letter})
    rounds = [r for r in (step(f"review-round-{n}") for n in range(1, 40)) if r]
    usage, rule = Meter().used(), config.limits()
    built = (folder / "steps/choice.json").exists()
    return {
        "id": folder.name, "name": plan.get("name", ""), "request": info["request"], "kind": plan.get("kind"),
        "summary": plan.get("summary", ""), "look": plan.get("look", ""), "promises": plan.get("promises", []),
        "status": info["status"], "running": running, "stage": info.get("stage", "Plan"), "stages": STAGES,
        "began": info.get("began"), "ended": info.get("ended"), "gaps": info.get("gaps", []), "out": info["out"],
        "team": [c for c in live if not c["ended"]] if running else [], "past": [c for c in live if c["ended"]][-15:][::-1],
        "designs": [] if choice and not running and info["status"] == "done" else designs, "chosen": choice,
        "pictures": pictures(folder, out), "changes": changes(out), "log": log[-60:][::-1],
        "problems": problems(folder, info, live, running, log),
        "issues": [{k: i[k] for k in ("id", "title", "severity", "state", "actual", "source")}
                   for i in config.read_json(folder / "issues.json", [])][::-1],
        "scores": [round(sum(r[k] for k in ("works", "looks", "ease", "delight")) / 4, 1) for r in rounds],
        "messages": [config.read_json(f, {}) for f in sorted((folder / "messages").glob("*.json"))],
        "can_try": built and (out / "factory.json").exists(),
        "use": {"project": round(usage.get("runs", {}).get(folder.name, 0), 1), "week": round(usage.get("projects", 0), 1),
                "limit": rule["week_share"], "plan": round(usage.get("plan_used", 0))},
        "now": time.time(),
    }


class Trial:
    """One running copy of a product, for the owner to try while the team goes on working."""

    def __init__(self):
        self.lock, self.state, self.stop = threading.Lock(), {"state": "none"}, threading.Event()
        self.thread: threading.Thread | None = None

    def start(self, folder: Path) -> None:
        with self.lock:
            self.end()
            self.stop, self.state = threading.Event(), {"state": "starting", "run": folder.name}
            self.thread = threading.Thread(target=self._serve, args=(folder, self.stop), daemon=True)
            self.thread.start()

    def end(self) -> None:
        self.stop.set()
        if self.thread:
            self.thread.join(20)
        self.state = {"state": "none"}

    def _serve(self, folder: Path, stop: threading.Event) -> None:
        try:
            out = Path(config.read_json(folder / "run.json", {})["out"])
            copy = shop.copy_project(out, folder / "looks/trial")
            facts, env = config.read_json(copy / "factory.json", {}), {}
            if not facts.get("start"):
                self.state = {"state": "tool", "run": folder.name, "use": f"cd {out}\n{facts.get('setup')}\n{facts.get('use')}"}
                return
            if (folder / "database").exists():
                env = {**shop.Database(folder / "database").start(), **shop.PNPM, "SERVE_DB": "trial"}
            with shop.serve(copy, f"({facts['setup']}) && {facts['start']}", facts.get("path") or "/", env) as url:
                self.state = {"state": "ready", "run": folder.name, "url": url + (facts.get("path") or "/")}
                stop.wait()
        except Exception as problem:
            self.state = {"state": "failed", "run": folder.name,
                          "why": "This version does not start right now. The team may be in the middle of a change. " + str(problem)[-300:]}


def go_on(folder: Path) -> None:
    subprocess.Popen([sys.executable, "-m", "factory", "resume", folder.name], cwd=Path.home(),
                     env={**os.environ, "PYTHONPATH": str(config.REPO)}, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def act(folder: Path, action: str, data: dict, trial: Trial) -> str:
    """Do what the owner asked. Returns an error to show, or nothing."""
    if action == "say":
        text = str(data.get("text", "")).strip()[:4000]
        if not text:
            return "Write something first."
        name = f"{int(time.time() * 1000)}"
        config.write_json(folder / "messages" / f"{name}.json", {"id": name, "at": time.time(), "text": text, "state": "sent"})
        if not alive(folder):
            go_on(folder)
    elif action == "pick":
        if data.get("letter") not in ("A", "B", "C"):
            return "No such design."
        if (folder / "steps/choice.json").exists():
            return "A design was already chosen. Tell the team in a message what you want instead."
        config.write_json(folder / "pick.json", {"winner": data["letter"]})
    elif action == "pause":
        pid = alive(folder)
        if pid:
            os.kill(pid, signal.SIGTERM)
    elif action == "continue":
        if not alive(folder):
            go_on(folder)
    elif action == "try":
        trial.start(folder)
    elif action == "close-try":
        trial.end()
    else:
        return "Unknown action."
    return ""


def make_server(port: int = PORT) -> ThreadingHTTPServer:
    key, trial = secrets.token_urlsafe(24), Trial()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code: int, body: bytes | str, kind: str = "application/json", rules: str = "default-src 'none'"):
            body = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            for name, value in {"Content-Type": kind, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                                "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                                "Content-Security-Policy": rules}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def allowed(self) -> bool:
            host = self.headers.get("Host", "")
            mine = {f"{h}:{self.server.server_address[1]}" for h in ("localhost", "127.0.0.1")}
            origin = self.headers.get("Origin")
            if host in mine and (origin is None or origin.removeprefix("http://") in mine):
                self.server.seen = time.time()
                return True
            self.send(403, "{}")
            return False

        def do_GET(self):
            if not self.allowed():
                return
            url = urlparse(self.path)
            ask = {k: v[0] for k, v in parse_qs(url.query).items()}
            folder = folder_of(ask.get("run", ""))
            if url.path == "/":
                nonce = secrets.token_urlsafe(12)
                page = PAGE.read_text().replace("{{KEY}}", key).replace("{{NONCE}}", nonce)
                self.send(200, page, "text/html; charset=utf-8",
                          f"default-src 'self'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'self'; "
                          "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            elif url.path == "/ping":
                self.send(200, '{"factory": true}')
            elif url.path == "/runs":
                runs = []
                for file in sorted(RUNS.glob("*/run.json"), reverse=True)[:30]:
                    info = config.read_json(file, {})
                    plan = config.read_json(file.parent / "steps/plan.json", {}).get("answer", {})
                    runs.append({"id": file.parent.name, "name": plan.get("name") or info.get("request", "")[:50],
                                 "running": bool(alive(file.parent)), "status": info.get("status")})
                self.send(200, json.dumps(runs))
            elif url.path == "/state" and folder:
                self.send(200, json.dumps({**view(folder), "trial": trial.state}))
            elif url.path == "/shot" and folder:
                file, out = Path(ask.get("file", "")).resolve(), Path(config.read_json(folder / "run.json", {})["out"]).resolve()
                inside = file.is_relative_to(folder.resolve()) or file.is_relative_to(out / "shots")
                if inside and file.parent.name == "shots" and file.suffix in (".png", ".jpg", ".jpeg") and file.is_file():
                    self.send(200, file.read_bytes(), "image/png" if file.suffix == ".png" else "image/jpeg")
                else:
                    self.send(404, "{}")
            elif url.path == "/design" and folder and ask.get("letter") in ("A", "B", "C"):
                file = folder / "versions" / ask["letter"] / "mockup.html"
                # Made by the team, so it is shown locked away from the dashboard and the internet.
                self.send(200, file.read_bytes(), "text/html; charset=utf-8",
                          "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                          "img-src data:; font-src data:") if file.is_file() else self.send(404, "{}")
            else:
                self.send(404, "{}")

        def do_POST(self):
            if not self.allowed():
                return
            size = int(self.headers.get("Content-Length") or 0)
            if not secrets.compare_digest(self.headers.get("X-Factory-Key", ""), key) or size > 20000:
                return self.send(403, json.dumps({"error": "This page is out of date. Reload it."}))
            try:
                data = json.loads(self.rfile.read(size) or "{}")
            except json.JSONDecodeError:
                return self.send(400, "{}")
            folder = folder_of(str(data.get("run", "")))
            if not folder:
                return self.send(404, json.dumps({"error": "No such project."}))
            error = act(folder, self.path.strip("/"), data, trial)
            self.send(400 if error else 200, json.dumps({"error": error}))

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads, server.seen, server.trial = True, time.time(), trial
    return server


def main() -> int:
    watch.marks = {"FACTORY_RUN": f"dashboard-{os.getpid()}"}
    server = make_server()

    def rest():
        """Close when nobody has looked for half an hour and nothing is being built."""
        while True:
            time.sleep(60)
            if time.time() - server.seen > 1800 and not any(alive(p.parent) for p in RUNS.glob("*/pid")):
                server.shutdown()

    threading.Thread(target=rest, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.trial.end()
        watch.sweep("FACTORY_RUN", f"dashboard-{os.getpid()}")
    return 0
