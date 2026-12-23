"""
Acceptance checks for scripts/doctor.py: the expected facts come out, nothing is guessed.

  python3 -m unittest discover -s scripts/tests -v

Synthetic jars and commands always run. The bench-app checks run only where lab.py has
built the jars (assets/bench-app/target/lab/<plain|saot>/), and are skipped otherwise.
"""
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
import doctor  # noqa: E402

LAB = ROOT / "assets" / "bench-app" / "target" / "lab"


def cls(major):
    return b"\xca\xfe\xba\xbe\x00\x00" + major.to_bytes(2, "big") + b"\x00" * 8


BOOT_MF = """Manifest-Version: 1.0
Main-Class: org.springframework.boot.loader.launch.JarLauncher
Start-Class: com.example.Demo
Spring-Boot-Version: 3.5.7
Build-Jdk-Spec: 21
Spring-Boot-Classes: BOOT-INF/classes/
Spring-Boot-Lib: BOOT-INF/lib/
"""


def make_jar(path, manifest, entries):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", manifest)
        for name, data in entries.items():
            z.writestr(name, data)
    return path


class JarLayer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_boot_fat_jar_with_jpa_and_devtools(self):
        jar = make_jar(self.tmp / "demo.jar", BOOT_MF, {
            "org/springframework/boot/loader/launch/JarLauncher.class": cls(61),
            "BOOT-INF/classes/com/example/Demo.class": cls(65),
            "BOOT-INF/classes/com/example/Repo.class": cls(65),
            "BOOT-INF/classes/application.yml": b"",
            "BOOT-INF/lib/hibernate-core-6.6.1.Final.jar": b"",
            "BOOT-INF/lib/spring-data-jpa-3.5.0.jar": b"",
            "BOOT-INF/lib/ojdbc11-23.5.0.24.07.jar": b"",
            "BOOT-INF/lib/spring-boot-devtools-3.5.7.jar": b"",
            "BOOT-INF/lib/flyway-core-11.1.0.jar": b"",
            "BOOT-INF/classpath.idx": b"",
        })
        f = doctor.jar_facts(jar)
        self.assertEqual(f["layout"]["value"], "spring-boot-fat-jar")
        self.assertEqual(f["manifest"]["Spring-Boot-Version"], "3.5.7")
        self.assertEqual(f["bytecode"]["start_class"]["java"], 21)
        self.assertEqual(f["bytecode"]["app_classes_max"]["java"], 21)
        self.assertEqual(f["app_classes"], 2)  # loader classes are not application classes
        self.assertFalse(f["spring_aot"]["present"])
        labels = {k: {x["label"] for x in v} for k, v in f["library_families"].items()}
        self.assertEqual(labels["data_access"], {"Hibernate ORM", "Spring Data JPA"})
        self.assertEqual(labels["jdbc_driver"], {"Oracle"})
        self.assertEqual(labels["dev_tools"], {"Spring Boot DevTools"})
        self.assertEqual(labels["migration"], {"Flyway"})
        self.assertTrue(f["indexes"]["classpath_idx"])
        self.assertFalse(f["indexes"]["layers_idx"])
        self.assertEqual(f["config_files"], ["BOOT-INF/classes/application.yml"])

    def test_spring_aot_classes_counted(self):
        jar = make_jar(self.tmp / "saot.jar", BOOT_MF, {
            "BOOT-INF/classes/com/example/Demo.class": cls(69),
            "BOOT-INF/classes/com/example/Demo__BeanDefinitions.class": cls(69),
            "BOOT-INF/classes/com/example/Repo__BeanDefinitions.class": cls(69),
            "BOOT-INF/classes/com/example/Demo__ApplicationContextInitializer.class": cls(69),
            "BOOT-INF/lib/spring-jdbc-6.2.1.jar": b"",
        })
        f = doctor.jar_facts(jar)
        self.assertTrue(f["spring_aot"]["present"])
        self.assertEqual(f["spring_aot"]["bean_definitions_classes"], 2)
        self.assertEqual(f["spring_aot"]["application_context_initializer_classes"], 1)
        self.assertEqual(f["bytecode"]["app_classes_max"]["java"], 25)

    def test_extracted_layout_reports_missing_libs(self):
        (self.tmp / "lib").mkdir()
        (self.tmp / "lib" / "a-1.0.jar").write_bytes(b"")
        mf = "Manifest-Version: 1.0\nMain-Class: com.example.Demo\nClass-Path: lib/a-1.0.jar lib/b-2.0.jar\n"
        jar = make_jar(self.tmp / "app.jar", mf, {"com/example/Demo.class": cls(65)})
        f = doctor.jar_facts(jar)
        self.assertEqual(f["layout"]["value"], "classpath-manifest")
        self.assertEqual(f["class_path_missing"], ["lib/b-2.0.jar"])
        self.assertEqual(f["bytecode"]["start_class"]["class"], "com.example.Demo")
        self.assertEqual(f["libraries"]["count"], 2)

    def test_unknowns_are_reported_not_guessed(self):
        jar = make_jar(self.tmp / "lib.jar", "Manifest-Version: 1.0\n", {"x/Y.class": cls(52)})
        f = doctor.jar_facts(jar)
        self.assertEqual(f["layout"]["value"], "plain-jar")
        self.assertNotIn("Spring-Boot-Version", f["manifest"])
        self.assertNotIn("start_class", f["bytecode"])
        (self.tmp / "bad.jar").write_text("not a zip")
        self.assertEqual(doctor.jar_facts(self.tmp / "bad.jar")["error"], "not a zip/jar file")
        self.assertEqual(doctor.jar_facts(self.tmp / "missing.jar")["error"], "file not found")


class LaunchLayer(unittest.TestCase):
    def test_prod_like_command(self):
        f = doctor.launch_facts(
            "java -XX:+UseZGC -javaagent:/opt/dynatrace/oneagent/agent.jar "
            "--add-opens java.base/java.lang=ALL-UNNAMED --add-opens=java.base/java.util=ALL-UNNAMED "
            "-XX:AOTCache=app.aot -XX:AOTMode=on -Xmx2g -XX:MaxRAMPercentage=75 -XX:ActiveProcessorCount=8 "
            "-Dspring.aot.enabled=true -jar app.jar --spring.profiles.active=prod")
        self.assertEqual(f["started_with"], {"kind": "jar", "value": "app.jar"})
        self.assertEqual(f["gc"]["value"], "ZGC")
        self.assertEqual(f["agents"], [{"kind": "javaagent", "value": "/opt/dynatrace/oneagent/agent.jar"}])
        self.assertEqual(f["module_options"]["add-opens"], ["java.base/java.lang=ALL-UNNAMED", "java.base/java.util=ALL-UNNAMED"])
        self.assertEqual(f["aot_cache"], {"AOTCache": "app.aot", "AOTMode": "on"})
        self.assertEqual(f["memory"], {"Xmx": "2g", "MaxRAMPercentage": "75"})
        self.assertEqual(f["cpu"], {"ActiveProcessorCount": "8"})
        self.assertEqual(f["spring_properties"], {"spring.aot.enabled": "true", "spring.profiles.active": "prod"})
        self.assertEqual(f["app_args"], ["--spring.profiles.active=prod"])

    def test_java_opts_come_first_and_last_value_wins(self):
        f = doctor.launch_facts("java -XX:+UseZGC -XX:TieredStopAtLevel=4 -jar app.jar",
                                ["-XX:+UseG1GC -XX:TieredStopAtLevel=1", "-agentpath:/opt/x/libagent.so=opt"])
        self.assertEqual(f["gc"]["value"], "ZGC")  # the command's own option comes after JAVA_OPTS
        self.assertEqual(f["jit"], {"TieredStopAtLevel": "4"})
        self.assertEqual(f["agents"], [{"kind": "agentpath", "value": "/opt/x/libagent.so=opt"}])

    def test_cds_main_class_and_no_gc(self):
        f = doctor.launch_facts("java -Xshare:auto -XX:SharedArchiveFile=app.jsa -cp app.jar:lib/* com.example.Demo arg1")
        self.assertEqual(f["started_with"], {"kind": "main_class", "value": "com.example.Demo"})
        self.assertEqual(f["cds"], {"SharedArchiveFile": "app.jsa", "Xshare": "auto"})
        self.assertIsNone(f["gc"]["value"])
        self.assertEqual(f["app_args"], ["arg1"])

    def test_options_only(self):
        f = doctor.launch_facts(None, ["-Xlog:class+load -XX:-TieredCompilation -XX:-AOTReplayTraining"])
        self.assertIn("unknown", f["started_with"])
        self.assertEqual(f["jit"], {"TieredCompilation": "off"})
        self.assertEqual(f["aot_cache"], {"AOTReplayTraining": "off"})
        self.assertEqual(f["diagnostic_options"], ["-Xlog:class+load"])
        self.assertIn("unknown", doctor.launch_facts(None, []))


FLAGS_SAMPLE = """[Global flags]
    ccstr AOTCache                                 =                                           {product} {default}
     bool AOTReplayTraining                        = true                                   {diagnostic} {default}
    ccstr ArchiveClassesAtExit                     =                                           {product} {default}
     intx TieredStopAtLevel                        = 4                                         {product} {default}
     uint ConcGCThreads                            = 2                                    {product} {ergonomic}
openjdk version "25.0.5" 2026-10-21
"""


class JvmFlags(unittest.TestCase):
    def test_parse_printflagsfinal(self):
        f = doctor.parse_flags(FLAGS_SAMPLE)
        self.assertEqual(set(f), {"AOTCache", "AOTReplayTraining", "ArchiveClassesAtExit", "TieredStopAtLevel", "ConcGCThreads"})
        self.assertEqual(f["AOTCache"], {"type": "ccstr", "value": "", "kind": "product"})
        self.assertEqual(f["AOTReplayTraining"]["kind"], "diagnostic")
        self.assertEqual(f["TieredStopAtLevel"]["value"], "4")

    def test_xx_names(self):
        self.assertEqual(doctor.xx_names(["-XX:+UseZGC", "-XX:AOTCache=a.aot", "-Xmx1g", "-XX:-AOTReplayTraining", "-jar"]),
                         ["UseZGC", "AOTCache", "AOTReplayTraining"])

    def test_query_against_the_real_jvm(self):
        q = doctor.flag_query(["TieredStopAtLevel", "NoSuchFlagAnywhere"])
        if "unknown" in q:
            self.skipTest(q["unknown"])
        self.assertTrue(q["TieredStopAtLevel"]["recognized"])
        self.assertFalse(q["NoSuchFlagAnywhere"]["recognized"])


class EnvLayer(unittest.TestCase):
    def test_env_has_every_key(self):
        f = doctor.env_facts()
        for k in ("os", "machine", "cpus", "python", "java", "containers", "cgroup", "cpu_limit_tools", "java_env_options", "java_home"):
            self.assertIn(k, f)
        self.assertIn("docker", f["containers"])


class Cli(unittest.TestCase):
    def test_json_output_and_file(self):
        out = Path(tempfile.mkdtemp()) / "facts.json"
        p = subprocess.run([sys.executable, str(SCRIPTS / "doctor.py"), "--cmd", "java -XX:+UseSerialGC -jar a.jar",
                            "--json", "--out", str(out)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["schema"], doctor.SCHEMA)
        self.assertEqual(json.loads(out.read_text())["launch"]["gc"]["value"], "Serial")


@unittest.skipUnless((LAB / "plain" / "bench-app.jar").exists(), "bench-app jars not built (python3 scripts/lab.py build ...)")
class BenchApp(unittest.TestCase):
    """The sample jar: facts we know from its pom.xml and build."""

    def check_common(self, f):
        self.assertEqual(f["manifest"]["Spring-Boot-Version"], "4.2.0")
        labels = {k: {x["label"] for x in v} for k, v in f["library_families"].items()}
        self.assertEqual(labels["data_access"], {"Spring JDBC (JdbcTemplate / JdbcClient)"})
        self.assertEqual(labels["jdbc_driver"], {"PostgreSQL", "H2"})  # both: lab.py uses H2 when there is no Docker
        self.assertEqual(labels["connection_pool"], {"HikariCP"})
        self.assertEqual(labels["web_server"], {"Tomcat"})
        self.assertEqual(labels["dev_tools"], set())

    def test_plain_fat_jar(self):
        f = doctor.jar_facts(LAB / "plain" / "bench-app.jar")
        self.check_common(f)
        self.assertEqual(f["layout"]["value"], "spring-boot-fat-jar")
        self.assertEqual(f["manifest"]["Start-Class"], "com.aotworks.bench.BenchApplication")
        self.assertFalse(f["spring_aot"]["present"])

    @unittest.skipUnless((LAB / "saot" / "bench-app.jar").exists(), "Spring AOT jar not built")
    def test_spring_aot_jar(self):
        f = doctor.jar_facts(LAB / "saot" / "bench-app.jar")
        self.check_common(f)
        self.assertTrue(f["spring_aot"]["present"])
        self.assertGreater(f["spring_aot"]["bean_definitions_classes"], 0)

    @unittest.skipUnless((LAB / "plain" / "ext" / "bench-app.jar").exists(), "extracted layout not built")
    def test_extracted_layout(self):
        f = doctor.jar_facts(LAB / "plain" / "ext" / "bench-app.jar")
        self.check_common(f)
        self.assertEqual(f["layout"]["value"], "classpath-manifest")
        self.assertEqual(f["class_path_missing"], [])
        self.assertEqual(f["bytecode"]["start_class"]["class"], "com.aotworks.bench.BenchApplication")


if __name__ == "__main__":
    unittest.main()
