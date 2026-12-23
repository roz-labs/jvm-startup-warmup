"""
Process control and host facts on this OS (scripts/proc.py). Runs on Linux, macOS and Windows.

The last test is the one that matters most on Windows: a JVM started the way lab.py starts
an AOT training run must write its cache when lab.py stops it. It runs only where the
`java` on PATH recognizes -XX:AOTCacheOutput (asked from the JVM, see doctor.jvm_flags).

  python3 -m unittest discover -s scripts/tests -v
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import doctor  # noqa: E402
import proc as P  # noqa: E402

GRACEFUL = "ctrl_c" if P.WINDOWS else "sigterm"

SLEEPER = "import time\nprint('READY', flush=True)\ntime.sleep(600)\n"
STUBBORN = ("import signal, time\n"
            "for s in ('SIGINT', 'SIGTERM', 'SIGBREAK'):\n"
            "    if hasattr(signal, s): signal.signal(getattr(signal, s), signal.SIG_IGN)\n"
            "print('READY', flush=True)\ntime.sleep(600)\n")

HOLD_JAVA = """
import java.util.*;
import java.util.concurrent.*;
public class Hold {
    public static void main(String[] a) throws Exception {
        Map<String, Integer> m = new ConcurrentHashMap<>();
        for (int i = 0; i < 1000; i++) m.merge(String.format("k%d", i % 10), i, Integer::sum);
        System.out.println("READY " + new TreeMap<>(m).firstKey());
        System.out.flush();
        if (a.length > 0) return;
        Thread.sleep(600_000);
    }
}
"""


def start(argv, log, **kw):
    f = open(log, "wb")
    p = subprocess.Popen(argv, stdout=f, stderr=subprocess.STDOUT, **P.spawn_kwargs(), **kw)
    p._log = f
    return p


def wait_ready(p, log, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if b"READY" in Path(log).read_bytes():
            return
        if p.poll() is not None:
            raise AssertionError(f"exited {p.returncode}: {Path(log).read_text(errors='replace')}")
        time.sleep(0.1)
    raise AssertionError("not ready: " + Path(log).read_text(errors="replace"))


class Stop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_child(self, code):
        log = self.d / "child.log"
        p = start([sys.executable, "-c", code], log)
        wait_ready(p, log)
        return p, log

    def test_graceful(self):
        p, _ = self.run_child(SLEEPER)
        self.assertEqual(P.stop(p, grace_s=20), GRACEFUL)
        p._log.close()

    def test_kill_after_grace(self):
        p, _ = self.run_child(STUBBORN)
        seen = []
        self.assertEqual(P.stop(p, grace_s=1, before_kill=lambda q: seen.append(q.pid)), "killed: no exit 1 s after " + GRACEFUL)
        self.assertEqual(seen, [p.pid])
        self.assertIsNotNone(p.poll())
        p._log.close()

    def test_already_exited(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"], **P.spawn_kwargs())
        p.wait()
        self.assertEqual(P.stop(p), "already_exited")


class Facts(unittest.TestCase):
    def test_memory_of_this_process(self):
        kb = P.tree_memory_kb(os.getpid())
        self.assertIsNotNone(kb)
        self.assertGreater(kb, 1000)

    def test_memory_unknown_pid(self):
        self.assertIsNone(P.tree_memory_kb(2 ** 31 - 2))

    def test_host_state(self):
        la = P.loadavg1()
        self.assertTrue(la is None or isinstance(la, float))
        if P.WINDOWS:
            self.assertIsNone(la)
        self.assertIn(P.power_source(), ("AC", "battery", "unknown", "n/a"))
        with P.KeepAwake() as k:
            self.assertIn(k.how, ("caffeinate", "SetThreadExecutionState", "none"))


class AotCacheOnStop(unittest.TestCase):
    """The JVM writes -XX:AOTCacheOutput on its exit path; stop() must take that path on every OS."""

    def test_cache_written_and_accepted(self):
        flags = doctor.jvm_flags("java")
        if not flags or "AOTCacheOutput" not in flags:
            if os.environ.get("LAB_REQUIRE_AOT_TEST"):  # set in CI: a skip there would hide the one check that matters
                self.fail("java on PATH does not recognize -XX:AOTCacheOutput")
            self.skipTest("java on PATH does not recognize -XX:AOTCacheOutput")
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "Hold.java").write_text(HOLD_JAVA, encoding="utf-8")
            (d / "classes").mkdir()
            subprocess.run(["javac", "-d", str(d / "classes"), str(d / "Hold.java")], check=True)
            jar = d / "hold.jar"  # the AOT cache accepts only jars (or empty directories) on the classpath
            subprocess.run(["jar", "cf", str(jar), "-C", str(d / "classes"), "."], check=True)
            cache, log = d / "hold.aot", d / "train.log"
            p = start(["java", f"-XX:AOTCacheOutput={cache}", "-cp", str(jar), "Hold"], log)
            try:
                wait_ready(p, log)
                how = P.stop(p, grace_s=120)
            finally:
                p._log.close()
            out = log.read_text(errors="replace")
            self.assertEqual(how, GRACEFUL, out)
            self.assertTrue(cache.exists(), f"no cache after stop ({how}):\n{out}")
            r = subprocess.run(["java", "-XX:AOTMode=on", f"-XX:AOTCache={cache}", "-cp", str(jar), "Hold", "x"],
                               capture_output=True, text=True, errors="replace")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("READY", r.stdout)


if __name__ == "__main__":
    unittest.main()
