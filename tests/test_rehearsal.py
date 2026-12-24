"""Runs the whole build line, start to finish, with a stand-in for Claude. Installs, checks, servers and the sandbox are real.
Run one kind alone with: python3 -m unittest tests.test_rehearsal.Rehearsal.test_small_game"""
import json, os, re, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOLS = Path.home() / ".software-factory/tools"


@unittest.skipUnless((TOOLS / "node_modules/.bin/srt").exists(), "run a first build to install the tools")
class Rehearsal(unittest.TestCase):
    def rehearse(self, kind, size="small", message="", note="", gaps=False):
        home = Path(tempfile.mkdtemp(prefix="rehearsal-", dir=TOOLS.parent)).resolve()   # the sandbox treats temp folders differently
        self.addCleanup(shutil.rmtree, home, True)
        (home / "bin").mkdir(); (home / "rehearse").write_text(f"{kind} {size}")
        shutil.copy2(REPO / "tests/fake_claude.py", home / "bin/claude")
        factory, run, out = home / "factory", home / "factory/runs/r1", home / "product"
        (factory).mkdir(); (factory / "tools").symlink_to(TOOLS)
        env = {**os.environ, "HOME": str(home), "FACTORY_HOME": str(factory), "PYTHONPATH": str(REPO), "FACTORY_QUIET": "1",
               "PATH": f"{home / 'bin'}:{os.environ['PATH']}"}
        setup = subprocess.run([sys.executable, "-c", "import json; from factory import config; print(json.dumps(config.setup()))"],
                               env=env, capture_output=True, text=True, check=True).stdout
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"id": "r1", "request": "a rehearsal", "out": str(out), "status": "building",
                                                  "setup": json.loads(setup)}))
        if message:
            (run / "messages").mkdir()
            (run / "messages/1.json").write_text(json.dumps({"id": "1", "at": time.time(), "text": message, "state": "sent"}))
        done = subprocess.run([sys.executable, "-m", "factory", "_work", str(run)], env=env, capture_output=True, text=True, timeout=int(os.environ.get("REHEARSE_LIMIT", 300)))
        log = (run / "log.txt").read_text() if (run / "log.txt").exists() else ""
        faults = (run / "faults.txt").read_text() if (run / "faults.txt").exists() else ""
        self.assertEqual(done.returncode, 0, f"{log}\n{faults}\n{done.stderr[-3000:]}")
        self.assertIn("Finished", log); self.assertIn("Fixing 1 issues", log); self.assertTrue((out / "REPORT.md").exists())
        if gaps:
            return run, out, log
        self.assertIn("Nothing the checks found", (out / "REPORT.md").read_text(), log)
        self.assertIn(note, re.sub(r"goes on: \n", "goes on: ", (home / "rehearsal.txt").read_text()))
        self.assertLessEqual(log.count("using the whole product"), 3)
        return run, out, log

    def test_small_game(self):
        run, _, log = self.rehearse("game", message="make it blue", note="goes on: THE OWNER SAID")
        self.assertNotIn("joining", log); self.assertNotIn("tiny playable", log)
        self.assertEqual(json.loads((run / "messages/1.json").read_text())["state"], "done")

    def test_big_game(self):
        _, out, log = self.rehearse("game", "big")
        self.assertIn("tiny playable", log); self.assertTrue((out / "src/a.ts").exists() and (out / "src/b.ts").exists())

    def test_what_cannot_be_repaired_becomes_a_gap(self):
        _, out, log = self.rehearse("tool", "medium", gaps=True)
        self.assertEqual(log.count("Repairing"), 2, log)
        self.assertIn("same thing is broken", (out / "REPORT.md").read_text())

    def test_website(self):
        self.rehearse("website")

    def test_tool(self):
        self.rehearse("tool")

    @unittest.skipUnless(os.environ.get("REHEARSE_APP"), "takes a minute; set REHEARSE_APP=1")
    def test_app(self):
        self.rehearse("app")


if __name__ == "__main__":
    unittest.main()
