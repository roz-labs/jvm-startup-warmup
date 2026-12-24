"""
lab.py diagnose (scripts/diagnose.py): the log readers on fixed text, and one real diagnosis run of a tiny
program with an AOT cache (where the JVM on PATH has one): JFR is started with jcmd after "ready", the cache
must still be used, and every log must be there.

  python3 -m unittest discover -s scripts/tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import diagnose as D  # noqa: E402
import doctor  # noqa: E402

CLASS_LOG = """\
[0.010s][info][class,load] java.lang.Object source: shared objects file
[0.011s][info][class,load] java.util.HashMap source: jrt:/java.base
[0.200s][info][class,load] org.springframework.core.SpringVersion source: jar:file:/x/app.jar!/BOOT-INF/lib/spring-core-7.0.1.jar!/
[0.300s][info][class,load] com.acme.App source: file:/x/ext/app.jar
[0.400s][info][class,load] com.acme.App$$Lambda/0x1 source: com.acme.App
[1.500s][info][class,load] jdk.jfr.Event source: jrt:/jdk.jfr
[1.600s][info][class,load] com.acme.Late source: shared objects file
[25.000s][info][class,load] com.acme.Shutdown source: file:/x/ext/lib/
not a class line
"""

COMP_LOG = """\
<?xml version='1.0' encoding='UTF-8'?>
<hotspot_log version='160 1'>
<task_queued compile_id='1' method='a b ()V' level='3' stamp='0.100'/>
<nmethod compile_id='1' compiler='c1' level='3' method='a b ()V' stamp='0.100'/>
<nmethod compile_id='2' compile_kind='c2n' compiler='' level='0' method='c d ()V' stamp='0.200'/>
<nmethod compile_id='3' compiler='c2' level='4' method='e f ()V' stamp='2.000'/>
<nmethod compile_id='4' compiler='c2' level='4' method='g h ()V' stamp='13.000'/>
<nmethod compile_id='5' compile_kind='osr' compiler='c1' level='2' method='i j ()V' stamp='30.000'/>
<make_not_entrant thread='1' reason='not used' compile_id='1' compiler='c1' level='3' stamp='3.000'/>
<uncommon_trap thread='7' reason='unstable_if' action='reinterpret' compile_id='3' stamp='4.000'/>
<deoptimized thread='7' reason='constraint' pc='0x1' compile_id='3' compiler='c2' level='4'>
<task compile_id='3'>
<uncommon_trap bci='3' reason='predicate' action='maybe_recompile'/>
</task>
</hotspot_log>
"""

MARKS = {"ready_uptime_s": 1.0, "load_end_uptime_s": 20.0}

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
        long end = System.currentTimeMillis() + 600_000;
        while (System.currentTimeMillis() < end) { m.merge("x" + (System.nanoTime() % 97), 1, Integer::sum); Thread.sleep(1); }
    }
}
"""


class Readers(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.d = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def test_source_groups(self):
        self.assertEqual(D.source_group("shared objects file"), ("cache", "shared objects file"))
        self.assertEqual(D.source_group("shared objects file (top)")[0], "cache")
        self.assertEqual(D.source_group("jrt:/java.base"), ("jdk", "jrt:/java.base"))
        self.assertEqual(D.source_group("jar:file:/x/app.jar!/BOOT-INF/lib/spring-core-7.0.1.jar!/"),
                         ("jar", "spring-core-7.0.1.jar"))
        self.assertEqual(D.source_group("file:/x/ext/lib/spring-core.jar"), ("jar", "spring-core.jar"))
        self.assertEqual(D.source_group("file:/C:/x/classes/"), ("jar", "/C:/x/classes"))
        self.assertEqual(D.source_group("__JVM_LookupDefineClass__"), ("other", "__JVM_LookupDefineClass__"))

    def test_classes_by_phase(self):
        (self.d / "c.log").write_text(CLASS_LOG, encoding="utf-8")
        f = D.class_facts(self.d / "c.log", MARKS)
        self.assertEqual(f["total"], 8)
        self.assertEqual(f["by_phase_and_kind"]["until_ready"], {"cache": 1, "jdk": 1, "jar": 2, "other": 1})
        self.assertEqual(f["by_phase_and_kind"]["load"], {"jdk": 1, "cache": 1})
        self.assertEqual(f["by_phase_and_kind"]["after_load"], {"jar": 1})
        self.assertEqual(f["by_package"]["com.acme"], {"not_cache": 3, "cache": 1})
        self.assertIn("jar: spring-core-7.0.1.jar", f["by_source"])

    def test_without_marks_phase_is_unknown(self):
        (self.d / "c.log").write_text(CLASS_LOG, encoding="utf-8")
        f = D.class_facts(self.d / "c.log", {})
        self.assertEqual(list(f["by_phase_and_kind"]), ["unknown"])

    def test_compilations(self):
        (self.d / "x.xml").write_text(COMP_LOG, encoding="utf-8")
        f = D.compilation_facts(self.d / "x.xml", MARKS)
        self.assertEqual(f["nmethods_by_phase"]["until_ready"], {"c1 level 3": 1, "- level 0": 1})
        self.assertEqual(f["nmethods_by_phase"]["load"], {"c2 level 4": 2})
        self.assertEqual(f["nmethods_by_phase"]["after_load"], {"c1 level 2": 1})
        self.assertEqual(f["load_buckets"], [{"from_s": 0, "level 4": 1}, {"from_s": 10, "level 4": 1}])
        self.assertEqual(f["last_bucket_level4_methods"], ["g h ()V"])
        self.assertEqual(f["made_not_entrant"], {"load": {"not used": 1}})
        self.assertEqual(f["runtime_uncommon_traps"], {"unstable_if / reinterpret": 1})  # not the parse-time one
        self.assertEqual(f["deoptimized"], {"constraint": 1})
        self.assertEqual(f["compile_kinds"], {"c2n": 1, "osr": 1})

    def test_missing_files(self):
        self.assertEqual(D.class_facts(self.d / "no", MARKS), {"present": False})
        self.assertEqual(D.compilation_facts(self.d / "no", MARKS), {"present": False})
        self.assertIsNone(D.aot_lines(self.d / "no"))
        self.assertEqual(D.jfr_facts(self.d / "no"), {"present": False})

    def test_last_uptime(self):
        (self.d / "c.log").write_text(CLASS_LOG + "[9.5", encoding="utf-8")  # a half-written last line
        self.assertEqual(D.last_uptime(self.d / "c.log"), 25.0)

    def test_jdk_tools_from_java_home(self):
        if not shutil.which("java"):
            self.skipTest("no java on PATH")
        for name in ("jcmd", "jfr"):
            self.assertTrue(Path(D.jdk_tool(name)).is_file(), D.jdk_tool(name))

    def test_flags_use_relative_forward_slash_paths(self):
        f = D.jvm_flags(Path("results") / "s" / "plain", "aot")
        self.assertTrue(any(x.startswith("-Xlog:class+load") and "file=results/s/plain/" in x for x in f), f)
        self.assertIn("-XX:LogFile=results/s/plain/compilation.xml", f)
        self.assertTrue(any(x.startswith("-Xlog:aot*=warning") for x in f), f)
        self.assertFalse(any("aot" in x for x in D.jvm_flags("x")))


class RealRun(unittest.TestCase):
    """A JVM with an AOT cache, diagnosed the way lab.py does it (JFR via jcmd after ready)."""

    def test_cache_kept_and_logs_written(self):
        flags = doctor.jvm_flags("java")
        if not flags or "AOTCacheOutput" not in flags:
            if os.environ.get("LAB_REQUIRE_AOT_TEST"):
                self.fail("java on PATH does not recognize -XX:AOTCacheOutput")
            self.skipTest("java on PATH does not recognize -XX:AOTCacheOutput")
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "Hold.java").write_text(HOLD_JAVA, encoding="utf-8")
            (d / "classes").mkdir()
            subprocess.run(["javac", "-d", str(d / "classes"), str(d / "Hold.java")], check=True)
            subprocess.run(["jar", "cf", str(d / "hold.jar"), "-C", str(d / "classes"), "."], check=True)
            subprocess.run(["java", "-XX:AOTCacheOutput=hold.aot", "-cp", "hold.jar", "Hold", "x"], cwd=d,
                           check=True, capture_output=True)
            self.assertTrue((d / "hold.aot").exists())
            out = d / "diag"

            def ready(p):
                end = time.monotonic() + 60
                while time.monotonic() < end:
                    if b"READY" in (out / "app.log").read_bytes():
                        return
                    if p.poll() is not None:
                        raise AssertionError((out / "app.log").read_text(errors="replace"))
                    time.sleep(0.1)
                raise AssertionError("not ready")

            argv = ["java", *D.jvm_flags("diag", "aot"), "-XX:AOTCache=hold.aot",
                    "-XX:OnOutOfMemoryError=echo left-in-a-record", "-cp", "hold.jar", "Hold"]
            marks = D.run_one(argv, out, ready, lambda: time.sleep(2), cwd=d, grace_s=120,
                              secrets={"PW": "left-in-a-record"})
            self.assertEqual(marks["private"], {D.JFR_FILE: "removed", D.COMP_LOG: "removed"})
            f = D.facts(out, marks)
            log = (out / "app.log").read_text(errors="replace")
            self.assertTrue(marks["jfr_start"]["ok"], marks)
            self.assertIsNotNone(marks["ready_uptime_s"], marks)
            self.assertIsNotNone(marks["load_end_uptime_s"], marks)
            self.assertIn(marks["stop"], ("sigterm", "ctrl_c"), log)
            until = f["classes"]["by_phase_and_kind"]["until_ready"]
            self.assertGreater(until.get("cache", 0), until.get("jdk", 0), json.dumps(f["classes"]["by_phase_and_kind"]))
            self.assertGreaterEqual(f["classes"]["by_package"]["(default package)"].get("cache", 0), 1)  # Hold itself
            self.assertEqual(f["cache_log"], [], f["cache_log"])
            self.assertTrue(f["jit"]["present"])
            self.assertTrue(f["jfr"]["present"])
            self.assertIn("events", f["jfr"])


if __name__ == "__main__":
    unittest.main()
