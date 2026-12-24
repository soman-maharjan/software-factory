"""The workshop: copies projects, runs their commands in a sandbox, serves them and keeps their history."""
from __future__ import annotations

import fnmatch
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from . import config, watch
from .claude import REGISTRIES, clean_env, kill_group

GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
       "-c", "user.name=Software Factory", "-c", "user.email=factory@localhost"]
IGNORE = "node_modules/\ndist/\n.env\n.env.local\n.DS_Store\n.verify/\n.run/\n.next/\n.next-*/\nshots/\n.venv/\n__pycache__/\n.factory/\n*.log\n"

PNPM = {"npm_config_store_dir": str(config.HOME / "cache/pnpm")}   # only for apps: npm complains about it


def git(folder: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run([*GIT, *args], cwd=folder, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
    if check and done.returncode:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip()[-400:]}")
    return done.stdout


def start_history(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / ".git").exists():
        git(folder, "init", "-q", "-b", "main")
    ignore = folder / ".gitignore"
    have = ignore.read_text() if ignore.exists() else ""
    missing = [l for l in IGNORE.splitlines() if l not in have.splitlines()]
    if missing:
        ignore.write_text(have.rstrip("\n") + ("\n" if have else "") + "\n".join(missing) + "\n")


def save(folder: Path, message: str) -> str:
    git(folder, "add", "-A")
    if git(folder, "status", "--porcelain").strip():
        git(folder, "commit", "-qm", message)
    return git(folder, "rev-parse", "HEAD").strip()


def changed(folder: Path) -> list[str]:
    """Files changed since the last save, as paths inside the project."""
    git(folder, "add", "-A")
    names = git(folder, "diff", "--cached", "--name-only", "--no-renames", "-z")
    return [n for n in names.split("\0") if n]


def copy_project(source: Path, target: Path) -> Path:
    """A full copy, including installed packages. On macOS it shares disk blocks, so it is quick and small."""
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    quick = ["cp", "-cRp"] if os.uname().sysname == "Darwin" else ["cp", "-a", "--reflink=auto"]
    if subprocess.run([*quick, str(source), str(target)], capture_output=True).returncode:
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(source, target, symlinks=True)
    shutil.rmtree(target / "shots", ignore_errors=True)
    return target


def owns(paths: list[str], name: str) -> bool:
    for rule in paths:
        rule = rule.removeprefix("./").rstrip("/")
        if name == rule or name.startswith(rule.removesuffix("/**").rstrip("*").rstrip("/") + "/") and \
                (rule.endswith("**") or not any(c in rule for c in "*?[")):
            return True
        if fnmatch.fnmatch(name, rule):
            return True
    return False


def bring_back(copy: Path, project: Path, paths: list[str], leftovers: Path) -> tuple[list[str], list[str]]:
    """Move a builder's own files into the project. Anything else goes aside for the lead to decide on."""
    taken, aside = [], []
    root = project.resolve()
    for name in changed(copy):
        source, mine = copy / name, owns(paths, name)
        target = (project if mine else leftovers) / name
        if source.is_symlink() or not str((root / name).parent.resolve()).startswith(str(root)):
            aside.append(name + " (a link, left out)")
            continue
        (taken if mine else aside).append(name)
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        elif mine:
            target.unlink(missing_ok=True)
    return taken, aside


def sandboxed(folder: Path, command: str, extra_read: list[Path] | None = None) -> tuple[list[str], Path]:
    """Wrap a project's own command: it can write only in its folder and reach only package registries."""
    folder = folder.resolve()
    tmp = Path(os.environ.get("TMPDIR", "/tmp")).resolve()
    rules = {
        "network": {"allowedDomains": REGISTRIES, "deniedDomains": [], "allowLocalBinding": True},
        "filesystem": {
            "denyRead": [str(Path.home())],
            "allowRead": [str(folder), str(config.TOOLS), str(config.HOME / "cache"), str(tmp),
                          *[str(p) for p in extra_read or []]],
            "allowWrite": [str(folder), str(config.HOME / "cache"), str(tmp), "/dev/null"],
            "denyWrite": [str(folder / ".git"), str(folder / ".claude")],
        },
    }
    handle, name = tempfile.mkstemp(prefix="factory-srt-", suffix=".json")
    with os.fdopen(handle, "w") as out:
        json.dump(rules, out)
    return [str(config.TOOLS / "node_modules/.bin/srt"), "-s", name, "-c", command], Path(name)


def run(folder: Path, command: str, minutes: float, env: dict | None = None) -> tuple[bool, str]:
    """Run one project command. Returns whether it passed, and the end of its output."""
    wrapped, rules = sandboxed(folder, command)
    job = secrets.token_hex(12)
    with tempfile.TemporaryFile("w+", errors="replace") as out:
        process = subprocess.Popen(wrapped, cwd=folder, env=clean_env({**(env or {}), "FACTORY_JOB": job}), stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code, note = _wait(process, minutes)
        finally:
            kill_group(process)
            watch.sweep("FACTORY_JOB", job)
            rules.unlink(missing_ok=True)
        out.seek(0)
        text = out.read()
    return code == 0, text[-7000:] + note


def _wait(process: subprocess.Popen, minutes: float) -> tuple[int, str]:
    """Wait for a command, but not for one that is stuck."""
    end, effort = time.monotonic() + minutes * 60, watch.Effort()
    while True:
        watch.beat()
        try:
            return process.wait(max(0.1, min(10, end - time.monotonic()))), ""
        except subprocess.TimeoutExpired:
            pass
        if time.monotonic() >= end:
            return 1, f"\nSTOPPED: it was still running after {minutes:g} minutes."
        programs = watch.table()
        if effort.quiet_for({process.pid} | watch.below(process.pid, programs), programs) > watch.STUCK:
            return 1, f"\nSTOPPED: it did nothing at all for {watch.STUCK / 60:g} minutes, so it was stuck."


def check(folder: Path, command: str, minutes: float, env: dict | None = None) -> tuple[bool, str]:
    """Run a check. A failure is tried once more on its own, so bad luck is not mistaken for a bug."""
    if not command:
        return True, ""
    ok, text = run(folder, command, minutes, env)
    return (ok, text) if ok else run(folder, command, minutes, env)


def free_port(pair: bool = False) -> int:
    for _ in range(50):
        with socket.socket() as one, socket.socket() as two:
            one.bind(("127.0.0.1", 0))
            port = one.getsockname()[1]
            if not pair:
                return port
            try:
                two.bind(("127.0.0.1", port + 1))
                return port
            except (OSError, OverflowError):
                continue
    raise RuntimeError("no free port found")


@contextmanager
def serve(folder: Path, command: str, path: str = "/", env: dict | None = None, minutes: float = 8):
    """Start the product and yield its address; stop everything it started afterwards."""
    port = free_port(pair=True)
    url = f"http://localhost:{port}"
    wrapped, rules = sandboxed(folder, command)
    log, job = folder / ".run-server.log", secrets.token_hex(12)
    with open(log, "w") as out:
        process = subprocess.Popen(wrapped, cwd=folder, env=clean_env({"PORT": str(port), **(env or {}), "FACTORY_JOB": job}),
                                   stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    try:
        end = time.time() + minutes * 60
        while True:
            watch.beat()
            try:
                urllib.request.urlopen(url + path, timeout=10)
                break
            except urllib.error.HTTPError as error:
                if error.code < 500:
                    break
            except OSError:
                pass
            if process.poll() is not None or time.time() > end:
                raise RuntimeError("The product did not start:\n" + log.read_text(errors="replace")[-4000:])
            time.sleep(0.5)
        yield url
    finally:
        kill_group(process)
        watch.sweep("FACTORY_JOB", job)
        rules.unlink(missing_ok=True)
        log.unlink(missing_ok=True)


class Database:
    """A private Postgres for one project, with its own folder, port and password. Yours is never used."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.bin = next((p for p in (Path("/opt/homebrew/opt/postgresql@16/bin"), Path("/usr/local/opt/postgresql@16/bin"),
                                     Path("/usr/lib/postgresql/16/bin")) if (p / "initdb").exists()), None)

    def start(self) -> dict:
        if not self.bin:
            raise RuntimeError("Apps need PostgreSQL 16. On a Mac: brew install postgresql@16")
        data, facts = self.folder / "data", self.folder / "facts.json"
        info = config.read_json(facts, {})
        env = {**os.environ, "LC_ALL": "en_US.UTF-8"}
        if not info:
            self.folder.mkdir(parents=True, exist_ok=True)
            if data.exists():
                shutil.rmtree(data)   # a half-made database from a crash
            info = {"port": free_port(), "password": secrets.token_hex(16)}
            pw = self.folder / "pw"
            pw.touch(0o600)
            pw.write_text(info["password"])
            subprocess.run([self.bin / "initdb", "-D", data, "-U", "factory", "-A", "scram-sha-256", f"--pwfile={pw}",
                            "-E", "UTF8"], check=True, capture_output=True, env=env)
            pw.unlink()
            config.write_json(facts, info)
            facts.chmod(0o600)
        if not self.running():
            subprocess.run([self.bin / "pg_ctl", "-D", data, "-w", "-l", self.folder / "log", "-o",
                            f"-p {info['port']} -c listen_addresses=127.0.0.1 -c unix_socket_directories='' -c max_connections=300",
                            "start"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=120)
        return {"DATABASE_URL": f"postgres://factory:{info['password']}@localhost:{info['port']}/app",
                "PGHOST": "localhost", "PGPORT": str(info["port"]), "PGUSER": "factory", "PGPASSWORD": info["password"],
                "PG_BIN": str(self.bin)}

    def running(self) -> bool:
        return subprocess.run([self.bin / "pg_ctl", "-D", self.folder / "data", "status"],
                              capture_output=True).returncode == 0

    def stop(self) -> None:
        if self.bin and (self.folder / "data").exists() and self.running():
            subprocess.run([self.bin / "pg_ctl", "-D", self.folder / "data", "-m", "fast", "-t", "30", "stop"], capture_output=True)
