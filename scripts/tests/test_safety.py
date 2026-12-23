"""
What lab.py decides on its own about the files it generates: one session at a time (machine lock), stamps only
for complete artifacts, untracked files in the --allow-dirty fingerprint, and curves.csv of a session.

  python3 -m unittest discover -s scripts/tests -v
"""
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
import lab  # noqa: E402
import proc  # noqa: E402

HOLD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import proc
lock = proc.MachineLock(Path(sys.argv[2]))
ok = lock.acquire({"pid": __import__("os").getpid(), "command": "lab.py run --label holder", "target": "bench-app",
                   "session": "results/lab/holder"})
print("HELD" if ok else "BUSY", flush=True)
time.sleep(120)
"""


def holder(lock_file):
    p = subprocess.Popen([sys.executable, "-c", HOLD, str(SCRIPTS), str(lock_file)], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "HELD"
    return p


def done(p):
    p.kill()
    p.wait()
    p.stdout.close()


class Lock(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.path = Path(self.t.name) / "lab.lock"

    def tearDown(self):
        self.t.cleanup()

    def test_second_holder_is_refused_and_sees_the_first(self):
        p = holder(self.path)
        try:
            other = proc.MachineLock(self.path)
            self.assertFalse(other.acquire({"pid": os.getpid()}))
            h = other.holder()
            self.assertEqual((h["pid"], h["session"]), (p.pid, "results/lab/holder"))
        finally:
            done(p)

    def test_killed_holder_leaves_no_lock(self):
        p = holder(self.path)
        done(p)  # kill: SIGKILL on Linux/macOS, TerminateProcess on Windows: no exit path runs
        mine = proc.MachineLock(self.path)
        self.assertTrue(mine.acquire({"pid": os.getpid()}))
        self.assertEqual(mine.holder()["pid"], os.getpid())  # the crashed holder's details are replaced
        mine.release()
        self.assertFalse(mine.info_path.exists())

    def test_release_lets_the_next_one_in(self):
        a, b = proc.MachineLock(self.path), proc.MachineLock(self.path)
        self.assertTrue(a.acquire({"pid": 1}))
        self.assertFalse(b.acquire({"pid": 2}))
        a.release()
        self.assertTrue(b.acquire({"pid": 2}))
        b.release()

    def test_lab_build_stops_at_once_naming_the_running_session(self):
        p = holder(self.path)
        try:
            t = time.monotonic()
            r = subprocess.run([sys.executable, str(SCRIPTS / "lab.py"), "build", "--mode", "plain"],
                               capture_output=True, text=True, env={**os.environ, "LAB_LOCK_DIR": str(self.path.parent)})
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertLess(time.monotonic() - t, 30)
            self.assertIn("another lab.py session is running", r.stdout)
            self.assertIn(f"pid: {p.pid}", r.stdout)
            self.assertIn("session: results/lab/holder", r.stdout)
            self.assertNotIn("building", r.stdout)
        finally:
            done(p)

    def test_dry_run_takes_no_lock(self):
        p = holder(self.path)
        try:
            r = subprocess.run([sys.executable, str(SCRIPTS / "lab.py"), "build", "--mode", "plain", "--dry-run"],
                               capture_output=True, text=True, env={**os.environ, "LAB_LOCK_DIR": str(self.path.parent)})
            self.assertNotIn("another lab.py session", r.stdout)
        finally:
            done(p)


class Stamp(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        d = Path(self.t.name)
        self.a = SimpleNamespace(key="jar:plain", kind="jar", deps=[], path=d / "app.jar",
                                 stamp_path=d / "app.jar.stamp.json")
        self.a.path.write_bytes(b"old")
        self.a.stamp_path.write_text(json.dumps({"stamp": "old"}), encoding="utf-8")

    def tearDown(self):
        self.t.cleanup()

    def builder(self, build):
        b = lab.Builder({}, "java", dry=False)
        b.status = lambda a: "stale"
        b.stamp = lambda a: "new"
        b.recipe = lambda a: {}
        b.build_jar = build
        return b

    def test_interrupted_build_leaves_no_stamp(self):
        def build(a):
            self.assertFalse(a.stamp_path.exists())  # gone while the build runs
            raise KeyboardInterrupt  # stands for a crash: nothing after this line runs
        with self.assertRaises(KeyboardInterrupt):
            self.builder(build).ensure(self.a)
        self.assertFalse(self.a.stamp_path.exists())

    def test_finished_build_writes_the_stamp(self):
        self.builder(lambda a: a.path.write_bytes(b"new")).ensure(self.a)
        self.assertEqual(json.loads(self.a.stamp_path.read_text(encoding="utf-8"))["stamp"], "new")


class RejectedCache(unittest.TestCase):
    """A cache built earlier and reused that the JVM rejects (e.g. a copied folder with new file times): built again
    once. A cache the JVM rejects right after it was built stops the session (verify_cache dies)."""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        d = Path(self.t.name)
        self.a = SimpleNamespace(key="aot:plain:10", kind="aot", deps=[], path=d / "c.aot", stamp_path=d / "c.aot.stamp.json")
        self.built, self.verified = [], []

    def tearDown(self):
        self.t.cleanup()

    def builder(self, answers):
        b = lab.Builder({}, "java", dry=False)
        b.status = lambda a: "fresh"
        b.build = lambda a, status: self.built.append(status)
        def verify(a, reused=False):
            self.verified.append(reused)
            return answers.pop(0)
        b.verify_cache = verify
        return b

    def test_rejected_reused_cache_is_built_again_once(self):
        self.builder([["[error][aot] shared class paths mismatch"], None]).ensure(self.a)
        self.assertEqual(self.built, ["rejected by the JVM"])
        self.assertEqual(self.verified, [True, False])  # the second answer is final (a rejection there stops)

    def test_accepted_cache_is_reused(self):
        self.builder([None]).ensure(self.a)
        self.assertEqual(self.built, [])


class NotGit(unittest.TestCase):
    def test_stops_with_the_reason(self):
        with tempfile.TemporaryDirectory() as d:
            saved = lab.T
            lab.T = {"name": "t", "_root": Path(d), "source": {"watch": ["."], "tree": ""}}
            try:
                with self.assertRaises(SystemExit) as e, mock.patch.object(lab, "log") as log:
                    lab.source_id(allow_dirty=False)
                self.assertEqual(e.exception.code, 2)
                self.assertIn("is not a git checkout", log.call_args[0][0])
            finally:
                lab.T = saved


@unittest.skipUnless(shutil.which("git"), "git not on PATH")
class Untracked(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.root = Path(self.t.name)
        g = lambda *c: subprocess.run(["git", "-C", str(self.root), *c], check=True, capture_output=True)
        g("init", "-q")
        g("config", "user.email", "t@example.com")
        g("config", "user.name", "t")
        (self.root / "app").mkdir()
        (self.root / "app" / "A.java").write_text("class A {}\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("app/ignored.txt\n", encoding="utf-8")
        g("add", ".")
        g("commit", "-qm", "x")
        self.saved = lab.T
        lab.T = {"name": "t", "_root": self.root, "source": {"watch": ["app"], "tree": "app"}}

    def tearDown(self):
        lab.T = self.saved
        self.t.cleanup()

    def sha(self):
        return lab.source_id(allow_dirty=True)["dirty_sha"]

    def test_clean_tree(self):
        self.assertIsNone(self.sha())

    def test_editing_an_untracked_file_changes_the_fingerprint(self):
        f = self.root / "app" / "new" / "deep" / "B.java"  # inside a new folder: -uall lists the file itself
        f.parent.mkdir(parents=True)
        f.write_text("class B {}\n", encoding="utf-8")
        first = self.sha()
        self.assertIsNotNone(first)
        self.assertEqual(self.sha(), first)  # nothing changed: same fingerprint, artifacts reused
        f.write_text("class B { int x; }\n", encoding="utf-8")
        self.assertNotEqual(self.sha(), first)

    def test_same_size_new_mtime_changes_the_fingerprint(self):
        f = self.root / "app" / "B.java"
        f.write_text("class B {}\n", encoding="utf-8")
        os.utime(f, ns=(1_000_000_000, 1_000_000_000))
        first = self.sha()
        f.write_text("class C {}\n", encoding="utf-8")  # same size
        os.utime(f, ns=(2_000_000_000, 2_000_000_000))
        self.assertNotEqual(self.sha(), first)

    def test_gitignored_files_are_out_of_scope(self):
        self.assertIsNone(self.sha())
        (self.root / "app" / "ignored.txt").write_text("x", encoding="utf-8")
        self.assertIsNone(self.sha())


class Curves(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.s = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def run_dir(self, cfg, n, p50, p99, rss, load_start_ms=1000, status="ok"):
        d = self.s / cfg / f"run-{n}"
        d.mkdir(parents=True)
        (d / "lab.json").write_text(json.dumps({"config": cfg, "status": status}), encoding="utf-8")
        (d / "run.json").write_text(json.dumps({"load_start_ms": load_start_ms}), encoding="utf-8")
        with open(d / "warmup.csv", "w", encoding="utf-8") as f:
            f.write("bucket_start_s,requests,errors,p50_ms,p90_ms,p99_ms,max_ms\n")
            for i, (a, b) in enumerate(zip(p50, p99)):
                f.write(f"{i}.000,10,0,{a},0,{b},0\n")
        with open(d / "rss.csv", "w", encoding="utf-8") as f:
            f.write("t_ms,rss_mb\n")
            for t, v in rss:
                f.write(f"{t},{v}\n")

    def test_medians_per_config_and_second(self):
        self.run_dir("plain", 1, [10, 4], [50, 9], [(500, 100), (1200, 200), (1700, 210), (2100, 300)])
        self.run_dir("plain", 2, [20, 6], [70, 11], [(1100, 220), (2500, 320)])
        self.run_dir("plain", 3, [30, 8, 1], [90, 13, 2], [])
        self.run_dir("plain", 4, [999], [999], [], status="failed")  # failed runs are left out
        self.run_dir("aot", 1, [3], [5], [(1000, 150)])
        out = lab.write_curves(self.s, ["aot", "plain"])
        with open(out, encoding="utf-8") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], lab.CURVE_COLUMNS)
        self.assertEqual(rows[1:], [
            ["aot", "0", "3.0", "5.0", "150.0", "1"],
            # s0: p50 median(10,20,30); RSS medians per run (205, 220) -> 212.5 (run 1: samples at 200 and 700 ms)
            ["plain", "0", "20.0", "70.0", "212.5", "3"],
            ["plain", "1", "6.0", "11.0", "310.0", "3"],
            ["plain", "2", "1.0", "2.0", "", "1"],
        ])


if __name__ == "__main__":
    unittest.main()
