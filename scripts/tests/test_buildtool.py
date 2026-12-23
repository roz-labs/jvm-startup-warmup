"""
Which Maven and which JDK lab.py builds with (buildtool.py).

  python3 -m unittest discover -s scripts/tests -v
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import buildtool  # noqa: E402

WIN = os.name == "nt"


def fake_maven(d, name, version):
    """A program that answers -v like Maven and reports the JAVA_HOME it was started with."""
    d.mkdir(parents=True, exist_ok=True)
    if WIN:
        p = d / (name + ".cmd")
        p.write_text(f"@echo off\r\necho Apache Maven {version} (fake)\r\necho Maven home: {d}\r\n"
                     f"echo Java version: 25, vendor: x, runtime: %JAVA_HOME%\r\n", encoding="utf-8")
    else:
        p = d / name
        p.write_text(f"#!/bin/sh\necho 'Apache Maven {version} (fake)'\necho 'Maven home: {d}'\n"
                     f"echo \"Java version: 25, vendor: x, runtime: $JAVA_HOME\"\n", encoding="utf-8")
        p.chmod(0o755)
    return p


class PickMaven(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.d = Path(self.t.name)
        self.project = self.d / "project"
        self.wrapper = fake_maven(self.project, "mvnw", "3.9.0")
        self.on_path = fake_maven(self.d / "bin", "mvn", "3.8.8")
        self.given = fake_maven(self.d / "given" / "bin", "mvn", "4.0.0")

    def tearDown(self):
        self.t.cleanup()

    def path(self, *dirs):
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join(map(str, dirs)) or os.devnull})

    def test_given_wins(self):
        with self.path(self.d / "bin"):
            m = buildtool.pick_maven(str(self.given), self.project)
        self.assertEqual((m["how"], Path(m["path"])), ("given (--maven)", self.given.resolve()))

    def test_given_maven_home(self):
        m = buildtool.pick_maven(str(self.d / "given"), self.project)
        self.assertEqual(Path(m["path"]), self.given.resolve())

    def test_given_missing(self):
        self.assertIn("no such file", buildtool.pick_maven(str(self.d / "nope"), self.project)["error"])

    def test_mvn_on_path_before_wrapper(self):
        with self.path(self.d / "bin"):
            m = buildtool.pick_maven(None, self.project)
        self.assertEqual(m["how"], "mvn on PATH")
        self.assertEqual(Path(m["path"]).resolve(), self.on_path.resolve())

    def test_wrapper_when_no_mvn(self):
        with self.path(self.d / "empty"):
            m = buildtool.pick_maven(None, self.project)
        self.assertEqual(Path(m["path"]), self.wrapper.resolve())
        self.assertTrue(m["how"].startswith("project wrapper"))

    def test_nothing(self):
        with self.path(self.d / "empty"):
            self.assertIn("no Maven", buildtool.pick_maven(None, self.d / "elsewhere")["error"])

    def test_version_and_the_jdk_it_runs_with(self):
        v = buildtool.maven_version(str(self.on_path), buildtool.build_env(str(self.d / "jdk25")))
        self.assertEqual(v["version"], "3.8.8")
        self.assertIn(str(self.d / "jdk25"), v["runtime"])  # JAVA_HOME given to the build

    def test_version_failure(self):
        self.assertIn("error", buildtool.maven_version(str(self.d / "nope")))


@unittest.skipUnless(shutil.which("java"), "no java on PATH")
class JavaHome(unittest.TestCase):
    def test_java_home_of_java_on_path(self):
        home = buildtool.java_home()
        self.assertTrue(home and (Path(home) / "bin" / ("java.exe" if WIN else "java")).is_file(), home)

    def test_build_env_overrides_java_home_only(self):
        with mock.patch.dict(os.environ, {"JAVA_HOME": "/somewhere/else", "LAB_X": "1"}):
            env = buildtool.build_env("/the/jdk")
        self.assertEqual((env["JAVA_HOME"], env["LAB_X"]), ("/the/jdk", "1"))


if __name__ == "__main__":
    unittest.main()
