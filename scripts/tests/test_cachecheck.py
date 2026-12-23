"""
doctor --cache (scripts/cachecheck.py): reading the JVM's -XX:+PrintSharedArchiveAndExit output, the option diff,
and a real JVM: a cache is valid for its own jar and invalid once a jar's timestamp changes.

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
import cachecheck as K  # noqa: E402
import doctor  # noqa: E402

VALID = """\
[0.024s][info][class,path] Reading classpath(s) from x.aot (size = 3)
[0.024s][info][class,path] (boot  ) [0] = /jdk/lib/modules
[0.024s][info][class,path] (app   ) [1] = /a/app.jar
[0.024s][info][class,path] (app   ) [2] = /a/lib/x.jar
[0.024s][info][class,path] Archived boot classpath validation: passed
[0.024s][info][class,path] Checking [1] '/b/app.jar' file
[0.024s][info][class,path] ok
[0.024s][info][class,path] Checking [2] '/b/lib/x.jar' file (from JAR manifest ClassPath attribute)
[0.024s][info][class,path] ok
[0.024s][info][class,path] Archived app classpath validation: passed
Static archive version 19
Shared Dictionary
Shared Builtin Dictionary
   0: java.lang.Object boot_loader
   1: com.acme.App app_loader
      - array: [Lcom.acme.App;
   2: com.acme.Other app_loader
Shared Unregistered Dictionary
Archived TrainingData Dictionary
   0: 0x2177 K com/acme/App[A] dep:x
  C com/acme/App[A].run()V#1L4 udeps=0
   1: 0x2178 M com/acme/App[A].run()V
Number of shared symbols: 10
VM version: OpenJDK 64-Bit Server VM (25.0.5.1+2-LTS) for linux-amd64

archive is valid
"""

TOUCHED = """\
[0.027s][info][class,path] (app   ) [1] = /a/app.jar
[0.027s][info][class,path] Checking [1] '/b/app.jar' file
[0.027s][warning][aot       ] This file is not the one used while building the AOT cache: '/b/app.jar', timestamp has changed
[0.027s][info   ][class,path] Archived app classpath validation: failed
[0.027s][error  ][aot       ] shared class paths mismatch
archive is invalid
"""

REJECTED = """\
[                    ] The saved state of UseCompressedOops and UseCompressedClassPointers is different from runtime, CDS will be disabled.
[0.043s][error  ][aot] Unable to use shared archive.
Error occurred during initialization of VM
Unable to use AOT cache.
"""

HOLD_JAVA = """
public class Hold {
    public static void main(String[] a) { System.out.println("READY " + new java.util.TreeMap<>(java.util.Map.of("a", 1)).firstKey()); }
}
"""


class Parse(unittest.TestCase):
    def test_valid(self):
        f = K.parse(VALID)
        self.assertEqual(f["verdict"], "valid")
        self.assertEqual(f["reasons"], [])
        self.assertEqual([x["path"] for x in f["recorded_classpath"]], ["/jdk/lib/modules", "/a/app.jar", "/a/lib/x.jar"])
        self.assertEqual([(x["index"], x["result"]) for x in f["checked"]], [(1, "ok"), (2, "ok")])
        self.assertEqual(f["checked"][1]["note"], "from JAR manifest ClassPath attribute")
        self.assertEqual(f["validation"]["Archived app classpath validation"], "passed")
        self.assertEqual(f["contents"]["classes"], {"Shared Builtin Dictionary: boot_loader": 1,
                                                    "Shared Builtin Dictionary: app_loader": 2})
        self.assertEqual(f["contents"]["training_data"], {"K": 1, "M": 1, "C": 1})
        self.assertEqual(f["archive_version"], "19")
        self.assertTrue(f["vm_version"].startswith("OpenJDK 64-Bit"))

    def test_touched(self):
        f = K.parse(TOUCHED)
        self.assertEqual(f["verdict"], "invalid")
        self.assertTrue(f["checked"][0]["result"].startswith("failed: This file is not the one"), f["checked"])
        self.assertEqual(len(f["reasons"]), 2)

    def test_rejected(self):
        f = K.parse(REJECTED)
        self.assertEqual(f["verdict"], "rejected")
        self.assertEqual(len(f["reasons"]), 4)  # incl. the undecorated "[   ]" line

    def test_check_argv_replaces_cache_options(self):
        argv, err = K.check_argv("c.aot", "java -Xmx1g -XX:AOTMode=auto -XX:AOTCache=old.aot --add-opens a/b=ALL-UNNAMED -jar app.jar --x")
        self.assertIsNone(err)
        self.assertEqual(argv, ["java", "-Xmx1g", "--add-opens=a/b=ALL-UNNAMED", "-XX:AOTCache=c.aot",
                                "-XX:+PrintSharedArchiveAndExit", "-jar", "app.jar"])
        self.assertEqual(K.check_argv("a.jsa", "java -cp x.jar com.A")[0][-3:],
                         ["-XX:SharedArchiveFile=a.jsa", "-XX:+PrintSharedArchiveAndExit", "com.A"])
        self.assertIsNotNone(K.check_argv("c.aot", "java -Xmx1g")[1])

    def test_option_diff(self):
        d = K.option_diff("java -XX:AOTCacheOutput=c.aot -Xmx1g -Dspring.context.exit=onRefresh -jar a.jar",
                          "java -Xmx1g --add-opens java.base/java.lang=ALL-UNNAMED -XX:AOTCache=c.aot -jar a.jar")
        self.assertEqual(d["only_in_training"], ["-Dspring.context.exit=onRefresh"])
        self.assertEqual(d["only_in_run"], ["--add-opens=java.base/java.lang=ALL-UNNAMED"])
        self.assertEqual(d["in_both"], 1)
        self.assertEqual(d["cache_options"], {"training": ["-XX:AOTCacheOutput=c.aot"], "run": ["-XX:AOTCache=c.aot"]})


class RealJvm(unittest.TestCase):
    def test_valid_then_timestamp_changed(self):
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
            jar, cache = d / "hold.jar", d / "hold.aot"
            subprocess.run(["jar", "cf", str(jar), "-C", str(d / "classes"), "."], check=True)
            subprocess.run(["java", f"-XX:AOTCacheOutput={cache}", "-cp", str(jar), "Hold"], check=True, capture_output=True)
            cmd = f"java -cp {jar} Hold"  # temp paths have no spaces; quotes stay in tokens on Windows (shlex posix=False)
            f = K.cache_facts(cache, cmd, train_cmd=f"java -XX:AOTCacheOutput={cache} -cp {jar} Hold")
            self.assertEqual(f["check"]["verdict"], "valid", f["check"].get("reasons"))
            self.assertTrue(f["check"]["checked"] and all(x["result"] == "ok" for x in f["check"]["checked"]), f["check"]["checked"])
            self.assertGreaterEqual(f["check"]["contents"]["classes"].get("Shared Builtin Dictionary: app_loader", 0), 1)
            self.assertEqual(f["option_diff"]["only_in_run"], [])
            st = jar.stat()
            os.utime(jar, (st.st_atime, st.st_mtime + 120))
            f = K.cache_facts(cache, cmd)
            self.assertEqual(f["check"]["verdict"], "invalid", f["check"])
            self.assertTrue(any("timestamp" in r for r in f["check"]["reasons"]), f["check"]["reasons"])


if __name__ == "__main__":
    unittest.main()
