"""The commands a person uses."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

from . import config, dashboard, lab, memory, shop, watch
from .claude import SessionFailed, Team
from .meter import LimitReached, Meter

RUNS = config.HOME / "runs"
PACKAGES = {"@playwright/mcp": "0.0.88", "@anthropic-ai/sandbox-runtime": "0.0.84", "pnpm": "10.34.6"}


def ready(quiet: bool = False) -> None:
    """Install the few tools the factory uses into its own folder. Nothing else on the computer changes."""
    if sys.platform not in ("darwin", "linux"):
        raise SystemExit("The factory runs on macOS and Linux.")
    for name in ("claude", "node", "npm", "git"):
        if not shutil.which(name):
            raise SystemExit(f"Please install {name} first.")
    mark = config.TOOLS / "ready.json"
    if config.read_json(mark, {}) == PACKAGES:
        return
    if not quiet:
        print("First run: installing the browser and sandbox tools")
    (config.TOOLS / "bin").mkdir(parents=True, exist_ok=True)
    config.write_json(config.TOOLS / "package.json", {"private": True, "dependencies": PACKAGES})
    subprocess.run(["npm", "install", "--no-audit", "--no-fund", "--silent"], cwd=config.TOOLS, check=True)
    subprocess.run([config.TOOLS / "node_modules/.bin/playwright", "install", "chromium"], cwd=config.TOOLS, check=True,
                   stdout=subprocess.DEVNULL)
    pnpm = config.TOOLS / "node_modules/pnpm/bin/pnpm.cjs"
    for name, text in {"pnpm": f'#!/bin/sh\nexec node "{pnpm}" "$@"\n',
                       "corepack": f'#!/bin/sh\n[ "$1" = pnpm ] && shift\nexec node "{pnpm}" "$@"\n'}.items():
        file = config.TOOLS / "bin" / name
        file.write_text(text)
        file.chmod(0o755)
    (config.HOME / "cache").mkdir(exist_ok=True)
    config.write_json(mark, PACKAGES)


def find(run: str | None) -> Path:
    runs = sorted(p.parent for p in RUNS.glob("*/run.json"))
    match = [r for r in runs if not run or run in r.name]
    if not match:
        raise SystemExit("No such project. See: factory status")
    return match[-1]


def show(run: str = "", quiet: bool = False) -> str:
    """Start the dashboard if it is not running yet, and open it."""
    url = f"http://localhost:{dashboard.PORT}"

    def up() -> bool:
        try:
            return b"factory" in urllib.request.urlopen(url + "/ping", timeout=2).read()
        except OSError:
            return False

    if not up():
        subprocess.Popen([sys.executable, "-m", "factory", "_dashboard"], cwd=Path.home(), start_new_session=True,
                         env={**os.environ, "PYTHONPATH": str(config.REPO)}, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            if up():
                break
            time.sleep(0.1)
        else:
            return f"The dashboard could not start. Another program may be using port {dashboard.PORT}."
    page = f"{url}/#{run}" if run else url
    if not quiet:
        webbrowser.open(page)
    return f"Watch it and talk to the team: {page}"


def build(args) -> int:
    request = " ".join(args.request).strip()
    if request == "-":
        request = sys.stdin.read().strip()
    elif len(args.request) == 1 and Path(request).suffix in (".md", ".txt") and Path(request).is_file():
        request = Path(request).read_text().strip()
    if not request:
        raise SystemExit('Say what to make, for example: factory build "a typing game about storms"')
    ready()
    words = "-".join(re.findall(r"[a-z0-9]+", request.lower())[:5])[:40] or "project"
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{words}"
    out = Path(args.out).expanduser().resolve() if args.out else Path.cwd() / words
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} already has files in it. Choose another folder with --out.")
    config.write_json(RUNS / name / "run.json", {"id": name, "request": request, "out": str(out), "kind": args.kind,
                                                 "setup": config.setup(), "trial": (lab.trial() or {}).get("at"), "status": "waiting", "asked": time.time()})
    print(show(name, args.quiet))
    return keep_going(RUNS / name)


def attend(child: subprocess.Popen, folder: Path) -> int:
    """Wait for the build, but restart it if it freezes. Looks are counted, so a sleeping computer is not mistaken for that."""
    pulse, last, missed = folder / "pulse", 0.0, 0
    pulse.touch()
    while True:
        try:
            return child.wait(30)
        except subprocess.TimeoutExpired:
            now = pulse.stat().st_mtime
            missed, last = (missed + 1 if now == last else 0), now
        if missed >= watch.FROZEN_TICKS:
            with open(folder / "log.txt", "a") as out:
                out.write(f"{time.strftime('%H:%M')}  The control room froze, so it is being restarted\n")
            with open(folder / "log.jsonl", "a") as out:
                out.write(json.dumps({"at": time.time(), "level": "warn", "text": "The control room froze, so it is being restarted"}) + "\n")
            child.kill()
            child.wait(30)
            return 1


def clean_up(folder: Path) -> None:
    """Stop everything this project started, however it was started."""
    watch.sweep("FACTORY_RUN", folder.name)
    if (folder / "database").exists():
        shop.Database(folder / "database").stop()


def keep_going(folder: Path) -> int:
    """Run the build line in its own process, and start it again from the last save if it crashes."""
    if dashboard.alive(folder):
        raise SystemExit("This project is already being built.")
    (folder / "pid").write_text(str(os.getpid()))
    awake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())]) if shutil.which("caffeinate") else None
    child: subprocess.Popen | None = None

    def end(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, end)
    clean_up(folder)   # leftovers of an earlier crash
    crashes, before = 0, -1
    try:
        while True:
            child = subprocess.Popen([sys.executable, "-m", "factory", "_work", str(folder)],
                                     env={**os.environ, "PYTHONPATH": str(config.REPO), "PYTHONUNBUFFERED": "1"}, start_new_session=True)
            code = attend(child, folder)
            clean_up(folder)
            if code in (0, 3):
                break
            steps = len(list((folder / "steps").glob("*.json")))
            crashes = 1 if steps > before else crashes + 1
            before = steps
            if crashes >= 2:   # the same place twice: more tries would only spend more
                info = config.read_json(folder / "run.json", {})
                last = [l["text"] for l in dashboard.lines(folder / "log.jsonl") if l["level"] == "warn"][-1:]
                config.write_json(folder / "run.json", {**info, "status": "stopped", "why": "It stopped twice at the same place: " + "".join(last)})
                lab.project_broke(folder)
                print("It stopped twice at the same place. To try again: factory resume", file=sys.stderr)
                return 1
            print(f"It stopped unexpectedly. Going on from the last save ({crashes})")
            time.sleep(5 * crashes)
    except KeyboardInterrupt:
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(30)
            except subprocess.TimeoutExpired:
                child.kill()
        clean_up(folder)
        print("\nPaused. To go on: factory resume")
        return 130
    finally:
        (folder / "pid").unlink(missing_ok=True)
        if awake:
            awake.terminate()
    if code == 0 and lab.state()["idea"] and config.limits()["upgrade_share"]:
        print(lab.upgrade())
    return code


def work(folder: Path) -> int:
    from .line import Line
    watch.marks, watch.pulse = {"FACTORY_RUN": folder.name}, folder / "pulse"
    line = Line(folder)

    def end(*_):
        line.team.stop()
        if line.db:
            line.db.stop()
        os._exit(130)

    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    try:
        info = line.work()
    except LimitReached as stop:
        print(f"{stop.why}. To go on later: factory resume")
        return 3
    except (SessionFailed, RuntimeError) as problem:
        line.log(f"Problem: {str(problem)[-1500:]}", "warn")
        return 1
    except Exception as problem:   # a fault in the factory itself: say so, never restart in silence
        (folder / "faults.txt").open("a").write(time.strftime("%d %b %H:%M\n") + traceback.format_exc() + "\n")
        line.log(f"The factory made a mistake and restarts from the last save: {type(problem).__name__}: {str(problem)[:200]}", "warn")
        return 1
    lab.after_project(folder)
    lab.tell(f"{line.plan['name']} is ready: {line.out}")
    return 0


def status(_) -> int:
    for folder in sorted(p.parent for p in RUNS.glob("*/run.json"))[-10:]:
        info = config.read_json(folder / "run.json", {})
        now = "building" if dashboard.alive(folder) else ("paused" if info["status"] in ("building", "waiting") else info["status"])
        log = folder / "log.txt"
        last = log.read_text().strip().split("\n")[-1] if log.exists() else ""
        print(f"{folder.name}\n  {now}. {last}\n  {info['out']}")
    used, rule = Meter().used(), config.limits()
    print(f"\nThis week the factory used about {used.get('projects', 0):.0f}% of your Claude plan on projects and "
          f"{used.get('upgrades', 0):.0f}% on upgrades. Its limit is {rule['week_share']}%.")
    return 0


def open_product(args) -> int:
    ready()
    folder = find(args.project)
    info = config.read_json(folder / "run.json", {})
    out = Path(info["out"])
    facts = config.read_json(out / "factory.json", {})
    if not facts.get("start"):
        print(f"This is a tool. In {out}: {facts.get('use')}")
        return 0
    db = shop.Database(folder / "database") if (folder / "database").exists() else None
    env = db.start() if db else {}
    try:
        with shop.serve(out, f"{facts['setup']} && {facts['start']}", facts.get("path") or "/", env) as url:
            print(f"Open at {url}{facts.get('path') or '/'}   Press Ctrl+C to close it.")
            if not args.quiet:
                webbrowser.open(url + (facts.get("path") or "/"))
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        print()
    finally:
        if db:
            db.stop()
    return 0


def limits(args) -> int:
    values = config.limits()
    new = {k: v for k, v in {"week_share": args.week, "upgrade_share": args.upgrades, "project_share": args.project,
                             "at_limit": args.at_limit}.items() if v is not None}
    if new:
        try:
            config.write_json(config.HOME / "limits.json", config.check_limits({**values, **new}))
        except ValueError as problem:
            raise SystemExit(str(problem))
        values = config.limits()
    print(f"Share of the weekly plan: {values['week_share']}%\nPart of that for upgrades: {values['upgrade_share']}%\n"
          f"Most for one project: {values['project_share']}%\nAt a limit: {values['at_limit']}")
    return 0


def taste(args) -> int:
    if not args.folders:
        print(memory.taste() or "Nothing yet. Show it projects you like: factory taste ~/projects/one ~/projects/two")
        return 0
    ready()
    folders = [Path(f).expanduser().resolve() for f in args.folders]
    for folder in folders:
        if not folder.is_dir():
            raise SystemExit(f"{folder} is not a folder")
    feeling = "dislikes" if args.disliked else "likes"
    team = Team(Meter(), config.setup(), lambda text, level="info": print(text), config.HOME / "taste-sessions")
    answer = team.ask("designer", f"""The owner {feeling} these projects: {', '.join(map(str, folders))}
Study how they look, feel, move, read and behave: styles, screens, pictures, words, game feel. You may only read.
Write at most 12 short, specific notes on what this says about the owner's taste, each useful for a different product, with the
evidence in brackets. Only what the files show. Leave out names, contact details and anything secret.""",
                      config.HOME / "desk", read=folders, label="taste")
    memory.add_taste(answer.text, f"From projects the owner {feeling}")
    print(answer.text)
    return 0


def feedback(args) -> int:
    folder = find(args.project)
    memory.add_taste(f"- About {folder.name[16:].replace('-', ' ')}: {' '.join(args.text)}", "The owner said")
    print("Remembered for every project from now on.")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_work"]:
        return work(Path(argv[1]))
    if argv[:1] == ["_dashboard"]:
        return dashboard.main()
    parser = argparse.ArgumentParser(prog="factory", description="One request in, a finished game, app, website or tool out.")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("build", help="make something")
    p.add_argument("request", nargs="+", help="what to make, a .md or .txt file, or - to read it from input")
    p.add_argument("--out", help="folder for the result")
    p.add_argument("--kind", choices=config.KINDS, help="decided for you if left out")
    p.add_argument("--quiet", action="store_true", help="do not open the dashboard in the browser")
    p.set_defaults(go=build)
    p = commands.add_parser("dashboard", help="watch the work live and talk to the team")
    p.add_argument("--quiet", action="store_true", help="only print the address")
    p.set_defaults(go=lambda a: (print(show("", a.quiet)), 0)[1])
    p = commands.add_parser("resume", help="go on with a project that was paused or stopped")
    p.add_argument("project", nargs="?")
    p.set_defaults(go=lambda a: (ready(), keep_going(find(a.project)))[1])
    commands.add_parser("status", help="see projects and AI use").set_defaults(go=status)
    p = commands.add_parser("open", help="start a finished product and open it")
    p.add_argument("project", nargs="?")
    p.add_argument("--quiet", action="store_true", help="do not open the browser")
    p.set_defaults(go=open_product)
    p = commands.add_parser("limits", help="see or set how much AI it may use")
    p.add_argument("--week", type=int, metavar="%", help="share of the weekly plan")
    p.add_argument("--upgrades", type=int, metavar="%", help="part of that for upgrades")
    p.add_argument("--project", type=int, metavar="%", help="most for one project")
    p.add_argument("--at-limit", choices=("wait", "stop"))
    p.set_defaults(go=limits)
    p = commands.add_parser("taste", help="teach it your taste from projects")
    p.add_argument("folders", nargs="*")
    p.add_argument("--disliked", action="store_true")
    p.set_defaults(go=taste)
    p = commands.add_parser("feedback", help="say what you think of a result")
    p.add_argument("text", nargs="+")
    p.add_argument("--project")
    p.set_defaults(go=feedback)
    commands.add_parser("upgrade", help="try the idea your last project gave, if there is one").set_defaults(
        go=lambda a: (ready(), print(lab.upgrade()), 0)[2])
    commands.add_parser("undo", help="take back the last upgrade").set_defaults(go=lambda a: (print(lab.undo()), 0)[1])
    args = parser.parse_args(argv)
    return args.go(args)
