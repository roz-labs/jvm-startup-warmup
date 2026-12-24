"""
The summary of a measured session (first section of report.md, printed by run and report).

  python3 -m unittest discover -s scripts/tests -v
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lab  # noqa: E402
import summary  # noqa: E402

AXES = {"warmup": 0, "compiler": "tiered", "profile": "on", "train": 60, "cpus": 0}
CACHE = {"kind": "aot", "build_s": 71.6, "size_mb": 152.9}
CHECKED = {**CACHE, "jvm_check": {"accepted": True, "option": "-XX:AOTMode=on"}}


def config(name, mode, axes=(), cache=None):
    return {"name": name, "mode": mode, "axes": {**AXES, **dict(axes)}, "cmd": ["java", "-jar", "app.jar"],
            "cost": {"jar:plain": {"kind": "jar", "build_s": 9.0}, **({"aot:plain:60": cache} if cache else {})}}


class Parts(unittest.TestCase):
    def parts(self, mode, **axes):
        return summary.parts(config("x", mode, axes), lab.C.MODES)

    def test_every_mode_is_described(self):
        for mode in lab.C.MODES:
            self.assertEqual(self.parts(mode) == [], mode == "plain", mode)

    def test_a_cache_and_its_jar_form_are_one_thing(self):
        self.assertEqual(self.parts("extracted"), ["extracted jar (libraries as separate files)"])
        self.assertEqual(self.parts("aot-trained", train=10),
                         ["AOT cache, trained with 10 s of load, used with the extracted jar (libraries as separate files)"])
        self.assertEqual(len(self.parts("saot-trained")), 2)
        self.assertEqual(len(self.parts("saot-appcds")), 2)

    def test_every_axis_that_is_not_default_is_described(self):
        base = len(self.parts("aot-trained"))
        for axis, value in (("warmup", 300), ("compiler", "c1"), ("profile", "noprof"), ("cpus", 2)):
            self.assertEqual(len(self.parts("aot-trained", **{axis: value})), base + 1, axis)
        self.assertEqual({"warmup", "compiler", "profile", "cpus", "train"}, set(lab.C.AXES))  # a new axis: add it

    def test_unknown_mode_of_another_version(self):
        self.assertIn("not recorded", summary.config_lines([config("x", "gone")], lab.C.MODES)[0])


class CacheAnswer(unittest.TestCase):
    def test_accepted_only_if_recorded(self):
        self.assertEqual(summary.cache_text(config("a", "aot-trained", cache=CHECKED)),
                         "the JVM accepted the cache in a start with -XX:AOTMode=on before the runs "
                         "(152.9 MB, trained in 71.6 s)")
        self.assertIn("was not recorded", summary.cache_text(config("a", "aot-trained", cache=CACHE)))
        self.assertIsNone(summary.cache_text(config("p", "plain")))


class Report(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.session = Path(self.t.name) / "20261222-000000-t"
        self.old_target, lab.T = lab.T, {"artifacts": "x"}

    def tearDown(self):
        lab.T = self.old_target
        self.t.cleanup()

    def run_dir(self, name, n, status="ok", power="AC", **run):
        d = self.session / name / f"run-{n}"
        d.mkdir(parents=True)
        (d / "run.json").write_text(json.dumps({"first_latency_ms": 100.0, "rss_ready_mb": 300, "rss_peak_mb": 300,
                                                **run}), encoding="utf-8")
        (d / "app.log").write_text("", encoding="utf-8")
        (d / "lab.json").write_text(json.dumps({"config": name, "round": n, "seq": n, "status": status,
                                                "power": power}), encoding="utf-8")

    def report(self, failures=(), expect=()):
        (self.session / "manifest.json").write_text(json.dumps({
            "started": "2026-12-22T00:00:00", "source": {"head": "0" * 40, "dirty": False}, "java": "openjdk 25",
            "host": {"machine": "arm64", "cpus": 8}, "runs": 2, "failures": list(failures), "expect": list(expect),
            "settings": {"duration_s": 0, "rate": 200, "warm_client": False, "settle": lab.C.SETTLE,
                         "probe_path": "/x", "probe_after_ready": True},
            "configs": [config("plain", "plain"), config("aot-trained", "aot-trained", cache=CHECKED)]}),
            encoding="utf-8")
        rep = lab.write_report(self.session)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lab.print_summary(rep)
        self.assertIn(out.getvalue().split("Details:")[0].strip(), rep.read_text(encoding="utf-8"))
        return out.getvalue()

    def test_phases_and_numbers(self):
        for n, (ready, spring, up) in enumerate(((3300, 2.8, 3.2), (3500, 3.0, 3.4)), 1):
            self.run_dir("plain", n, ready_ms=ready, spring_started_s=spring, process_running_s=up)
            self.run_dir("aot-trained", n, ready_ms=1500, spring_started_s=1.2, process_running_s=1.4)
        text = self.report(expect=["aot-trained vs plain: ready_ms <= -30%"])
        self.assertIn("| plain | 2 | 3400 (3300–3500) | 400 | 2900 (2800–3000) | 100.0 | 300 |", text)
        self.assertIn("| aot-trained | 2 | 1500 | 200 | 1200 | 100.0 | 300 |", text)
        self.assertIn("- `plain`: `java -jar` of the normal build.", text)
        self.assertIn("- `aot-trained`: AOT cache, trained with 60 s of load, used with the extracted jar", text)
        self.assertIn("**PASS**", text)
        self.assertIn("which part of the Spring Boot start", text)
        self.assertIn("- why one config is faster or slower than another", text)
        self.assertIn("- which part of the first request takes the time", text)
        self.assertIn("`<config>/run-N/app.log`", text)
        self.assertNotIn("## Commands", text)

    def test_one_config_is_not_compared(self):
        self.assertNotIn("than another", "\n".join(summary.not_measured(loaded=False)))

    def test_no_spring_log_line(self):
        self.run_dir("plain", 1, ready_ms=3300)
        text = self.report()
        self.assertNotIn("Spring Boot start ms", text)
        self.assertIn("logged no Spring Boot start time", text)
        self.assertIn("| aot-trained | 0 | – |", text)

    def test_failures_and_battery_are_in_the_summary(self):
        self.run_dir("plain", 1, ready_ms=3300, power="Battery")
        self.run_dir("aot-trained", 1, status="failed")
        text = self.report(failures=["aot-trained run 1: app exited with 1"])
        self.assertIn("1 run(s) not on AC power", text)
        self.assertIn("aot-trained run 1: app exited with 1", text)


if __name__ == "__main__":
    unittest.main()
