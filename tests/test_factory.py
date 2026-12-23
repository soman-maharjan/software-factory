import json, os, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from pathlib import Path
from unittest import mock

os.environ["FACTORY_HOME"] = tempfile.mkdtemp(prefix="factory-test-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from factory import claude, config, dashboard, lab, memory, shop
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
        m = Meter(run="a"); m.report(event(.0)); m.report(event(.26))
        with self.assertRaises(LimitReached) as got: m.check()
        self.assertIsNone(got.exception.until)

    def test_week_cap_waits_for_reset(self):
        for run, a, b in (("a", 0, .25), ("b", .25, .52)):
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
            ("week_share", "100"), ("limits.week_share", "100"), ("samples", "x"), ("good_score", "0"), ("models.lead", "--dangerously-skip-permissions"),
            ("models.boss", "opus"), ("effort.lead", "max!"), ("builders.big", "500"), ("models.lead", "sonnet"), ("builders.big", "4"))])
        self.assertEqual(patch, {"models": {"lead": "sonnet"}, "builders": {"big": 4}})

    def test_only_a_clear_win_counts(self):
        self.assertTrue(lab.won([6] * 5, [7] * 5))
        self.assertFalse(lab.won([6] * 5, [6.5] * 5))
        self.assertFalse(lab.won([6] * 5, [9, 9, 9, 9, 5]))
        self.assertFalse(lab.won([6] * 3, [9] * 3))

    def test_worse_projects_undo_the_switch(self):
        now = time.time()
        config.write_json(config.HOME / "setup.json", {"models": {"lead": "new"}})
        config.write_json(lab.STATE, {"last_look": now, "tried": [], "scores": [{"at": now - 100, "score": 8}] * 3 + [{"at": now - 1, "score": 6}] * 2,
                                      "switches": [{"title": "t", "before": {}, "at": now - 50}]})
        with mock.patch.object(lab, "tell"): lab.after_project(6, {})
        self.assertEqual(config.setup()["models"]["lead"], "opus")
        self.assertIn("no upgrade", lab.undo())


class Memory(unittest.TestCase):
    def test_lessons_that_hurt_are_dropped(self):
        memory.learn("game", [{"text": "Do this"}], [], {})
        lesson = memory.recall("game")
        for _ in range(2): memory.learn("game", [], lesson, {lesson[0]["id"]: "hurt"})
        self.assertEqual(memory.recall("game"), [])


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
        with patch, mock.patch.object(claude, "IDLE_SECONDS", 1), mock.patch.object(claude.time, "sleep"):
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
