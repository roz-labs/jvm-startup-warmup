"""
--cpus: how this OS gives the app N CPUs (proc.cpu_limit), that a child really runs that way,
what a JVM started that way reports, and how lab.py names and records it.

  python3 -m unittest discover -s scripts/tests -v
"""
import os
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lab  # noqa: E402
import proc as P  # noqa: E402

# a child that prints the CPUs it may run on (Linux: sched_getaffinity, Windows: process affinity mask)
SHOW_CPUS = r"""
import os, sys
if hasattr(os, "sched_getaffinity"):
    print(",".join(map(str, sorted(os.sched_getaffinity(0)))))
else:
    import ctypes
    k = ctypes.WinDLL("kernel32"); k.GetCurrentProcess.restype = ctypes.c_void_p
    pm, sm = ctypes.c_size_t(), ctypes.c_size_t()
    k.GetProcessAffinityMask(ctypes.c_void_p(k.GetCurrentProcess()), ctypes.byref(pm), ctypes.byref(sm))
    print(",".join(str(i) for i in range(64) if pm.value >> i & 1))
"""


class Limit(unittest.TestCase):
    def test_no_limit(self):
        self.assertIsNone(P.cpu_limit(0))

    def test_more_than_this_machine_has(self):
        with self.assertRaises(ValueError):
            P.cpu_limit((os.cpu_count() or 1) + 1)

    def test_mechanism_of_this_os(self):
        lim = P.cpu_limit(1)
        if sys.platform == "darwin":
            self.assertEqual(lim["mechanism"], "jvm_flag")
            self.assertEqual(lim["jvm_flags"], ["-XX:ActiveProcessorCount=1"])
        elif hasattr(os, "sched_getaffinity") or os.name == "nt":
            self.assertEqual(lim["mechanism"], "affinity")
            self.assertEqual(len(lim["app"]), 1)
            self.assertNotIn(lim["app"][0], lim["rest"])

    def test_child_runs_only_on_its_cpus(self):
        lim = P.cpu_limit(1)
        if lim["mechanism"] != "affinity":
            self.skipTest("this OS cannot bind a process to CPUs")
        before = P.run([sys.executable, "-c", SHOW_CPUS], capture_output=True, text=True).stdout.strip()
        p = P.run([sys.executable, "-c", SHOW_CPUS], lim["app"], capture_output=True, text=True)
        self.assertEqual(p.stdout.strip(), str(lim["app"][0]))
        after = P.run([sys.executable, "-c", SHOW_CPUS], capture_output=True, text=True).stdout.strip()
        self.assertEqual(before, after)  # Windows: this process got its own mask back



class Naming(unittest.TestCase):
    def setUp(self):
        lab.use_target("bench-app")
        lab.use_db(persist=False)

    def test_config_name_and_artifact(self):
        cfg = lab.parse_config("aot-trained+t10+cpu1")
        self.assertEqual(cfg.values["cpus"], 1)
        cache = lab.arts_for(cfg)[-1]
        self.assertEqual(cache.path.name, "aot-t10-cpu1.aot")
        self.assertEqual(cache.key, "aot:plain:10:cpu1")
        r = lab.Builder({"app_tree": "x", "dirty_sha": None}, "java", True).recipe(cache)
        self.assertEqual(r["cpus"]["n"], 1)

    def test_without_cpus_nothing_changes(self):
        cache = lab.arts_for(lab.parse_config("aot-trained+t10"))[-1]
        self.assertEqual(cache.path.name, "aot-t10.aot")
        r = lab.Builder({"app_tree": "x", "dirty_sha": None}, "java", True).recipe(cache)
        self.assertNotIn("cpus", r)

    @unittest.skipUnless(shutil.which("java"), "no java on PATH")
    def test_jvm_sees_the_limit(self):
        lim = lab.cpu_limit(1)  # adds -XX:ActiveProcessorCount where a bound JVM still reports more CPUs
        self.assertEqual(P.jvm_sees(lim), 1, lim)
        if lim["mechanism"] == "affinity+jvm_flag":
            self.assertIn("-XX:ActiveProcessorCount=1", lab.launch_cmd(lab.parse_config("plain+cpu1")))

    def test_jars_are_shared(self):
        a = [x.key for x in lab.arts_for(lab.parse_config("aot-trained+t10+cpu1"))]
        self.assertIn("jar:plain", a)
        self.assertIn("ext:plain", a)


if __name__ == "__main__":
    unittest.main()
