import json, os, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from pathlib import Path
from unittest import mock

os.environ["FACTORY_QUIET"] = "1"
os.environ["FACTORY_HOME"] = tempfile.mkdtemp(prefix="factory-test-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from factory import claude, cli, config, dashboard, lab, memory, shop, watch
from factory.line import Line
from factory.meter import LimitReached, Meter

SOON = int(time.time()) + 86400


def event(used, status="allowed", reset=SOON):
    return {"status": status, "resetsAt": reset, "unifiedWindows": {"seven_day": {"utilization": used, "resetsAt": reset, "status": status}}}


class Limits(unittest.TestCase):
    def setUp(self):
        (config.HOME / "usage.json").unlink(missing_ok=True)
        (config.HOME / "limits.json").unlink(missing_ok=True)

    def test_only_the_rise_counts(self):
        m = Meter(run="a")
        m.report(event(.40)); m.report(event(.43))
        self.assertAlmostEqual(m.used()["projects"], 3)

    def test_two_builds_do_not_count_twice(self):
        a, b = Meter(run="a"), Meter(run="b")
        for m in (a, b): m.report(event(.10))
        a.report(event(.12)); b.report(event(.12))
        self.assertAlmostEqual(a.used()["projects"], 2)

    def test_use_between_builds_is_not_the_factorys(self):
        Meter().report(event(.10)); Meter().report(event(.50))
        self.assertAlmostEqual(Meter().used()["projects"], 0)

    def test_project_cap_needs_the_user(self):
        m = Meter(run="a"); m.report(event(.0)); m.report(event(.29))
        with self.assertRaises(LimitReached) as got: m.check()
        self.assertIsNone(got.exception.until)

    def test_week_cap_waits_for_reset(self):
        for run, a, b in (("a", 0, .25), ("b", .25, .58)):
            m = Meter(run=run); m.report(event(a)); m.report(event(b))
        with self.assertRaises(LimitReached) as got: Meter(run="c").check()
        self.assertEqual(got.exception.until, SOON)

    def test_new_week_starts_at_zero(self):
        m = Meter(run="a"); m.report(event(.0)); m.report(event(.26))
        m.report(event(.01, reset=SOON + 7 * 86400)); m.check()

    def test_plan_limit_blocks(self):
        m = Meter(); m.report(event(1, "rejected"))
        with self.assertRaises(LimitReached): m.check()

    def test_lab_has_its_own_share(self):
        m = Meter("upgrades"); m.report(event(.0)); m.report(event(.10))
        with self.assertRaises(LimitReached): m.check()
        Meter().check()

    def test_bad_limits_refused(self):
        for bad in ({"week_share": 0}, {"week_share": 101}, {"at_limit": "ignore"}):
            with self.assertRaises(ValueError): config.check_limits({**config.LIMITS, **bad})


class Lab(unittest.TestCase):
    def test_challenger_cannot_touch_protected_things(self):
        patch = lab.clean([{"path": p, "value": v} for p, v in (
            ("week_share", "100"), ("limits.week_share", "100"), ("samples", "x"), ("good_score", "0"), ("least_score", "0"), ("extra.critic", "be kind"), ("versions_to_prove", "1"), ("models.lead", "--dangerously-skip-permissions"),
            ("models.boss", "opus"), ("effort.lead", "max!"), ("builders.big", "500"), ("models.lead", "sonnet"), ("builders.big", "4"))])
        self.assertEqual(patch, {"models": {"lead": "sonnet"}, "builders": {"big": 4}})

    def trying(self, scores, usd=1.0, before=8, kind="game"):
        now = time.time()
        project = lambda at, score, money, trial=None: {"run": str(at), "at": at, "kind": kind, "size": "small", "score": score,
                                                       "gaps": 0, "trial": trial, "minutes": 10, "usd": money, "repairs": 1}
        config.write_json(config.HOME / "setup.json", {"models": {"lead": "new"}})
        config.write_json(lab.STATE, {"projects": [project(now - 100 + n, before, 1.0) for n in range(3)] +
                                      [project(now + n, s, usd, now) for n, s in enumerate(scores)],
                                      "switches": [{"title": "t", "before": {}, "at": now, "trying": True}]})
        with mock.patch.object(lab, "tell") as tell: lab.decide()
        return tell.call_args[0][0] if tell.called else ""

    def test_one_project_decides_nothing(self):
        self.assertEqual(self.trying([7], usd=2.0), ""); self.assertTrue(lab.trial())

    def test_kept_after_three_good_projects(self):
        self.assertIn("Kept", self.trying([8, 8, 9], usd=1.2)); self.assertIsNone(lab.trial())
        self.assertEqual(config.setup()["models"]["lead"], "new")

    def test_undone_when_worse_dearer_or_broken(self):
        for text, scores, usd in (("lower scores", [7, 7, 7], 1), ("more AI use", [8, 8, 8], 2), ("clearly worse", [5], 1)):
            self.assertIn(text, self.trying(scores, usd)); self.assertEqual(config.setup()["models"]["lead"], "opus")
        self.assertIn("no upgrade", lab.undo())

    def test_step_must_be_cheaper_or_clearly_better(self):
        r = lambda mark, usd, checks=True: [{"mark": mark, "usd": usd, "checks": checks}] * 3
        self.assertTrue(lab.better(r(8, 1), r(8, .7))); self.assertTrue(lab.better(r(7, 1), r(8, 1.2)))
        for new in (r(7, .5), r(8, 1), r(9, 2), r(9, .5, False)): self.assertFalse(lab.better(r(8, 1), new))

    def test_facts_from_real_records(self):
        folder = Path(tempfile.mkdtemp()); (folder / "sessions").mkdir()
        # The order of the fields is Claude Code's: the type does not come first.
        done = lambda ms, usd: '{"duration_api_ms":1,"session_id":"s","total_cost_usd":%s,"is_error":false,"duration_ms":%s,"type":"result"}\n' % (usd, ms)
        (folder / "sessions/1224-015807-fix-round-1-3760.jsonl").write_text(
            '{"type":"user","message":{"content":[{"tool_use_id":"t","is_error":true,"content":"no","type":"tool_result"}]}}\n' + done(60000, .5) + done(60000, .75))
        (folder / "sessions/1224-015907-plan-3760.jsonl").write_text('{"type":"system"}\n')
        found = lab.facts(folder)
        self.assertEqual((found["minutes"], found["usd"], found["repairs"], found["unfinished"]), (2.0, .75, 1, 1))
        self.assertEqual(found["steps"]["fix-round-1"]["errors"], 1)

    def test_idea_from_project_to_trial(self):
        folder = config.HOME / "runs/lab1"; out = Path(tempfile.mkdtemp())
        config.write_json(folder / "run.json", {"out": str(out)})
        config.write_json(folder / "asks/1.json", {"role": "helper", "label": "lessons", "task": "x", "schema": None, "write": False,
                                                   "shell": False, "browse": None, "inside": False, "commit": "", "usd": 1, "answer": "a"})
        config.write_json(lab.STATE, {"projects": [{"run": str(n), "at": n} for n in range(3)]}); (config.HOME / "setup.json").unlink(missing_ok=True)
        idea = {"found": True, "title": "cheaper", "why": "w", "changes": [{"path": "models.helper", "value": "haiku"}]}
        lab.take_idea(idea, config.setup())
        calls = []
        def ask(self, role, task, cwd, **k):
            calls.append(self.setup["models"]["helper"])
            if k.get("label") == "judge":
                return claude.Answer("", {"marks": [{"name": f"R{n}", "mark": 8, "why": ""} for n in range(1, 7)]}, "s", .1)
            return claude.Answer("a", None, "s", .5 if calls[-1] == "haiku" else 1)
        with mock.patch.object(claude.Team, "ask", ask), mock.patch.object(lab, "tell"):
            self.assertIn("on trial", lab.upgrade(lambda *a: None))
        self.assertEqual(calls, ["sonnet"] * 2 + ["haiku"] * 3 + ["sonnet"])
        self.assertEqual(config.setup()["models"]["helper"], "haiku"); self.assertIn("0 of 3", lab.upgrade())


class Memory(unittest.TestCase):
    def test_lessons_need_proof_and_go_when_they_hurt(self):
        memory.learn("game", "p1", [{"text": "Do this"}], [], [], {})
        lesson = memory.waiting("game")
        self.assertEqual(memory.recall("game"), [])
        memory.learn("game", "p1", [], [lesson[0]["id"]], [], {}); memory.learn("game", "p2", [], [lesson[0]["id"]], [], {})
        self.assertEqual(memory.recall("game"), [])
        memory.learn("game", "p3", [], [lesson[0]["id"]], [], {})
        self.assertEqual(len(memory.recall("game")), 1)
        for _ in range(2): memory.learn("game", "p4", [], [], lesson, {lesson[0]["id"]: "hurt"})
        self.assertEqual(memory.recall("game"), [])


class Using(unittest.TestCase):
    def test_people_at_the_same_time_do_not_share_a_folder(self):
        home = Path(tempfile.mkdtemp()).resolve(); snap = home / "snap"; snap.mkdir()
        (snap / "factory.json").write_text(json.dumps({"start": "mkdir built && exec python3 -m http.server $PORT --bind 127.0.0.1"}))
        line = Line.__new__(Line)
        line.folder, line.kit, line.env = home, {"served": True, "starter": None}, {}
        plain = lambda folder, command, *_: (["bash", "-c", command], home / "rules")
        with mock.patch.object(shop, "sandboxed", plain), line._served(snap) as one, line._served(snap) as two:   # the second mkdir would fail in a shared folder
            self.assertNotEqual(one, two)
        self.assertFalse((snap / "built").exists()); self.assertEqual(list((home / "looks").iterdir()), [])


class Shop(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()

    def test_ownership(self):
        self.assertTrue(shop.owns(["src/shop/**"], "src/shop/a/b.ts"))
        self.assertTrue(shop.owns(["src/shop"], "src/shop/a.ts"))
        self.assertTrue(shop.owns(["src/*.css"], "src/a.css"))
        self.assertFalse(shop.owns(["src/shop/**"], "src/shopping/a.ts"))
        self.assertFalse(shop.owns(["src/shop/**"], "package.json"))

    def test_only_owned_files_come_back(self):
        out, copy = self.dir / "out", self.dir / "copy"
        shop.start_history(out)
        (out / "a").mkdir(); (out / "a/old.txt").write_text("1"); (out / "shared.txt").write_text("1")
        shop.save(out, "x"); shop.copy_project(out, copy)
        (copy / "a/new.txt").write_text("2"); (copy / "a/old.txt").unlink(); (copy / "shared.txt").write_text("2")
        (copy / "a/link").symlink_to("/etc/hosts")
        taken, aside = shop.bring_back(copy, out, ["a/**"], self.dir / "left")
        self.assertEqual(sorted(taken), ["a/new.txt", "a/old.txt"])
        self.assertFalse((out / "a/old.txt").exists()); self.assertFalse((out / "a/link").is_symlink())
        self.assertEqual((out / "shared.txt").read_text(), "1"); self.assertEqual((self.dir / "left/shared.txt").read_text(), "2")
        self.assertEqual(len(aside), 2)

    def test_planted_git_hooks_do_not_run(self):
        shop.start_history(self.dir)
        hook = self.dir / ".git/hooks/pre-commit"; hook.parent.mkdir(exist_ok=True); hook.write_text("#!/bin/sh\ntouch HACKED\n"); hook.chmod(0o755)
        (self.dir / "f").write_text("x"); shop.save(self.dir, "x")
        self.assertFalse((self.dir / "HACKED").exists())

    def test_overlapping_parts_are_pulled_apart(self):
        part = lambda i, *o: {"id": i, "owns": list(o)}
        waves = Line._untangle({"waves": [[part("a", "src/x/**"), part("b", "src/x/y.ts"), part("c", "src/z/**")]]}, 6)["waves"]
        self.assertEqual([[p["id"] for p in w] for w in waves], [["a", "c"], ["b"]])


class Sessions(unittest.TestCase):
    def fake(self, body):
        folder = Path(tempfile.mkdtemp()); tool = folder / "claude"
        tool.write_text(f"#!{sys.executable}\nimport sys, json, time, os\nfirst = sys.stdin.readline()\nargs = sys.argv\n{body}\n"); tool.chmod(0o755)
        return mock.patch.dict(os.environ, {"PATH": f"{folder}:{os.environ['PATH']}", "MARK": str(folder / "mark")}), folder

    def team(self, folder):
        (config.HOME / "usage.json").unlink(missing_ok=True)
        return claude.Team(Meter(run="t"), config.setup(), lambda *a: None, folder / "s")

    def test_silent_session_is_resumed(self):
        patch, folder = self.fake(f"""
mark = {str(Path(tempfile.gettempdir()) / f'mark-{os.getpid()}')!r}
if not os.path.exists(mark):
    open(mark, 'w').close(); print(json.dumps({{'type': 'system', 'session_id': 's1'}}), flush=True); time.sleep(60)
print(json.dumps({{'type': 'result', 'result': 'resumed' if '--resume' in args and 's1' in args else 'fresh', 'session_id': 's1'}}))""")
        with patch, mock.patch.object(claude, "TICK", .2), mock.patch.object(watch, "SILENT", 1), mock.patch.object(claude.time, "sleep"):
            self.assertEqual(self.team(folder).ask("lead", "x", folder / "w").text, "resumed")

    def test_secrets_stay_out(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "x", "ANTHROPIC_API_KEY": "x", "AWS_SECRET_ACCESS_KEY": "x"}):
            self.assertFalse({"GITHUB_TOKEN", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY"} & set(claude.clean_env()))

    def test_critic_has_no_shell_and_no_code(self):
        patch, folder = self.fake("print(json.dumps({'type': 'result', 'result': args[args.index('--tools') + 1]}))")
        with patch:
            tools = self.team(folder).ask("critic", "x", folder / "w", browse=["http://localhost:1"]).text
        self.assertNotIn("Bash", tools); self.assertNotIn("Edit", tools)

    def test_owner_reaches_a_working_session(self):
        patch, folder = self.fake("""
print(json.dumps({'type': 'system', 'session_id': 's'}), flush=True)
heard = json.loads(sys.stdin.readline())['message']['content'][0]['text']
print(json.dumps({'type': 'result', 'result': heard}), flush=True)""")
        team = self.team(folder)
        def speak():
            while not team.board.working(): time.sleep(.05)
            team.board.working()[0].say("make it blue")
        with patch:
            threading.Thread(target=speak).start()
            self.assertEqual(team.ask("lead", "x", folder / "w").text, "make it blue")
        self.assertEqual(team.board.working(), [])


    def test_sleep_and_lost_internet_are_not_failures(self):
        patch, folder = self.fake(f"""
count = {str(Path(tempfile.gettempdir()) / f'count-{os.getpid()}')!r}
n = len(open(count).read()) if os.path.exists(count) else 0
open(count, 'a').write('x')
print(json.dumps({{'type': 'result', 'result': 'API Error: Your computer went to sleep mid-response.' if n < 6 else 'done', 'is_error': n < 6, 'session_id': 's1'}}))""")
        net = [False] + [True] * 20
        with patch, mock.patch.object(claude, "online", lambda: net.pop(0)), mock.patch.object(claude.time, "sleep"):
            self.assertEqual(self.team(folder).ask("lead", "x", folder / "w").text, "done")

    def test_same_error_over_and_over_is_stopped(self):
        patch, folder = self.fake("""
print(json.dumps({'type': 'assistant', 'session_id': 's', 'message': {'content': []}}), flush=True)
for n in range(8):
    print(json.dumps({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't', 'is_error': True, 'content': f'Error {n} in /a/b{n}/c.ts: something is really not right here at all'}]}}), flush=True)
time.sleep(60)""")
        with patch, mock.patch.object(claude, "online", lambda: True), mock.patch.object(claude.time, "sleep"):
            with self.assertRaisesRegex(claude.SessionFailed, "same error"):
                self.team(folder).ask("lead", "x", folder / "w")

    def test_builder_goes_on_and_a_fresh_mind_gets_the_full_task(self):
        patch, folder = self.fake("""
old = '--resume' in args
print(json.dumps({'type': 'result', 'result': 'No conversation found' if old else first, 'is_error': old, 'session_id': 's'}), flush=True)""")
        with patch, mock.patch.object(claude, "online", lambda: True):
            self.assertIn("everything", self.team(folder).ask("lead", "short", folder / "w", after="gone", fresh="everything").text)

    def test_refused_command_is_not_a_crash(self):
        patch, folder = self.fake("""
print(json.dumps({'type': 'system', 'subtype': 'permission_denied', 'message': 'Permission to use Bash has been denied'}), flush=True)
print(json.dumps({'type': 'result', 'result': 'went on'}), flush=True)""")
        with patch:
            self.assertEqual(self.team(folder).ask("lead", "x", folder / "w").text, "went on")

    def test_cut_off_work_goes_on_in_the_same_conversation(self):
        patch, folder = self.fake("""
if '--resume' in args and args[args.index('--resume') + 1] == 's9':
    print(json.dumps({'type': 'result', 'result': 'same: ' + first[-40:], 'session_id': 's9'}), flush=True)
else:
    print(json.dumps({'type': 'assistant', 'session_id': 's9', 'message': {'content': []}}), flush=True); time.sleep(60)""")
        with patch:
            team = self.team(folder)
            def pause():
                while not team.unfinished("job", folder / "w"): time.sleep(.05)
                team.stop()
            threading.Thread(target=pause).start()
            with self.assertRaises(KeyboardInterrupt):
                team.ask("lead", "x", folder / "w", label="job")
            again = self.team(folder)
            self.assertIn("same", again.ask("lead", "make it red", folder / "w", label="job").text)
            self.assertEqual(again.unfinished("job", folder / "w"), "")

    def test_does_not_wait_after_the_answer(self):
        patch, folder = self.fake("""
print(json.dumps({'type': 'result', 'result': 'done'}), flush=True)
time.sleep(60)""")
        began = time.time()
        with patch, mock.patch.object(claude, "LAST_WORDS", .5):
            self.assertEqual(self.team(folder).ask("lead", "x", folder / "w").text, "done")
        self.assertLess(time.time() - began, 10)

    def test_stuck_command_is_stopped_and_session_goes_on(self):
        patch, folder = self.fake("""
import subprocess
print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 't', 'name': 'Bash', 'input': {'command': 'x'}}]}}), flush=True)
code = subprocess.run(['sleep', '60']).returncode
told = json.loads(sys.stdin.readline())['message']['content'][0]['text']
print(json.dumps({'type': 'result', 'result': f"{code} {'start-app' in told}"}), flush=True)""")
        with patch, mock.patch.object(claude, "TICK", .2), mock.patch.object(watch, "STUCK", 1):
            self.assertEqual(self.team(folder).ask("lead", "x", folder / "w").text, "-15 True")

    def test_detached_server_is_stopped(self):
        patch, folder = self.fake(f"""
import subprocess
p = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(60)'], start_new_session=True, stdout=subprocess.DEVNULL)
print(json.dumps({{'type': 'result', 'result': str(p.pid)}}), flush=True)""")
        with patch:
            pid = int(self.team(folder).ask("lead", "x", folder / "w").text)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class NothingRunsForever(unittest.TestCase):
    def test_busy_is_not_stuck(self):
        busy = subprocess.Popen([sys.executable, "-c", "while True: pass"])
        idle = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            time.sleep(.5)
            one, two = watch.Effort(), watch.Effort()
            for _ in range(4):
                programs = watch.table(); time.sleep(.5)
                quiet = one.quiet_for({busy.pid}, programs), two.quiet_for({idle.pid}, programs)
            self.assertLess(quiet[0], 1); self.assertGreater(quiet[1], 1.4)
        finally:
            busy.kill(); idle.kill(); busy.wait(); idle.wait()

    def test_frozen_control_room_is_restarted(self):
        folder = Path(tempfile.mkdtemp())
        class Child:
            killed = False
            def wait(self, seconds):
                if self.killed: return -9
                raise subprocess.TimeoutExpired("x", seconds)
            def kill(self): self.killed = True
        child = Child()
        self.assertEqual(cli.attend(child, folder), 1)
        self.assertTrue(child.killed); self.assertIn("froze", (folder / "log.txt").read_text())

    def test_start_app_returns_and_stop_app_stops(self):
        bin = Path(tempfile.mkdtemp()); watch.install(bin)
        env = {**os.environ, "PATH": f"{bin}:{os.environ['PATH']}", "TMPDIR": str(bin)}
        port = str(shop.free_port())
        go = lambda *a: subprocess.run(a, env=env, capture_output=True, text=True, timeout=20)
        up = go("start-app", port, sys.executable, "-m", "http.server", "$PORT", "--bind", "127.0.0.1")
        self.assertEqual(up.returncode, 0, up.stdout)
        go("stop-app", port)
        self.assertNotEqual(go("curl", "-s", "-m", "2", f"http://127.0.0.1:{port}/").returncode, 0)
        self.assertEqual(go("start-app", port, "exit 3").returncode, 1)


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.run_folder = dashboard.RUNS / "r1"
        out = Path(tempfile.mkdtemp())
        config.write_json(self.run_folder / "run.json", {"id": "r1", "request": "x", "out": str(out), "status": "building"})
        self.server = dashboard.make_server(0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()

    def ask(self, path, headers=None, data=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(request) as answer: return answer.status, answer.read().decode()
        except urllib.error.HTTPError as error:
            with error: return error.code, ""

    def test_shows_the_project(self):
        code, text = self.ask("/state?run=r1")
        self.assertEqual(code, 200); self.assertIn("paused", json.loads(text)["problems"][0])

    def test_other_pages_cannot_give_orders(self):
        body = json.dumps({"run": "r1", "text": "delete it"}).encode()
        self.assertEqual(self.ask("/say", data=body)[0], 403)
        key = self.ask("/")[1].split("KEY='")[1].split("'")[0]
        self.assertEqual(self.ask("/say", {"X-Factory-Key": key, "Origin": "http://localhost:3000"}, body)[0], 403)
        self.assertEqual(self.ask("/state?run=r1", {"Host": "evil.example"})[0], 403)
        self.assertFalse((self.run_folder / "messages").exists())
        with mock.patch.object(dashboard, "go_on") as go:
            self.assertEqual(self.ask("/say", {"X-Factory-Key": key}, body)[0], 200)
        go.assert_called_once(); self.assertEqual(len(list((self.run_folder / "messages").glob("*.json"))), 1)

    def test_only_pictures_can_be_read(self):
        for file in ("/etc/passwd", str(self.run_folder / "run.json"), str(self.run_folder / "shots/../run.json")):
            self.assertEqual(self.ask("/shot?run=r1&file=" + file)[0], 404)
        self.assertEqual(self.ask("/state?run=../r1")[0], 404)


if __name__ == "__main__":
    unittest.main()
