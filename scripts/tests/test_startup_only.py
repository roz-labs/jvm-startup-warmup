"""
Startup-only runs (--duration-s 0: no load, so no warmup.csv) and sessions with failed runs (exit status).

  python3 -m unittest discover -s scripts/tests -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lab  # noqa: E402

RUN = {"ready_ms": 1361.9, "first_latency_ms": 69.9, "rss_ready_mb": 407.4, "rss_peak_mb": 410.0}
LOAD_KEYS = ("s0_p99", "s0_max", "p99_s1_5", "settle_s", "load_p99", "errors")


class StartupOnly(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.session = Path(self.t.name) / "20261222-000000-t"
        self.old_target, lab.T = lab.T, {}

    def tearDown(self):
        lab.T = self.old_target
        self.t.cleanup()

    def run_dir(self, run, seconds=None):
        d = self.session / "plain" / "run-1"
        d.mkdir(parents=True)
        (d / "run.json").write_text(json.dumps(run), encoding="utf-8")
        (d / "app.log").write_text("Started\n", encoding="utf-8")
        (d / "lab.json").write_text(json.dumps({"config": "plain", "round": 1, "seq": 1, "status": "ok",
                                                "power": "AC"}), encoding="utf-8")
        if seconds:
            (d / "warmup.csv").write_text("bucket_start_s,p50_ms,p99_ms,max_ms\n" + "".join(
                f"{i},2.0,{10 + i}.0,30.0\n" for i in range(seconds)), encoding="utf-8")
        return d

    def manifest(self, duration_s):
        (self.session / "manifest.json").write_text(json.dumps({
            "started": "2026-12-22T00:00:00", "source": {"head": "0" * 40, "dirty": False}, "java": "openjdk 25",
            "host": {"machine": "arm64", "cpus": 8}, "runs": 1, "failures": [],
            "settings": {"duration_s": duration_s, "rate": 200, "warm_client": duration_s > 0, "settle": lab.C.SETTLE,
                         "probe_path": "/x", "probe_after_ready": True},
            "configs": [{"name": "plain", "axes": {}, "cmd": ["java", "-jar", "app.jar"]}]}), encoding="utf-8")

    def test_metrics_without_load(self):
        m = lab.run_metrics(self.run_dir(RUN))
        self.assertEqual((m["ready_ms"], m["cold_req_ms"]), (1361.9, 69.9))
        self.assertEqual([m[k] for k in LOAD_KEYS], [None] * len(LOAD_KEYS))
        self.assertEqual(lab.run_line(m), "ready 1362 ms, cold req 69.9 ms, RSS 407 MB")

    def test_metrics_with_load(self):
        m = lab.run_metrics(self.run_dir({**RUN, "load": {"p99_ms": 12.0, "errors": 0}}, seconds=30))
        self.assertEqual((m["s0_p99"], m["p99_s1_5"], m["load_p99"], m["errors"]), (10.0, 13.0, 12.0, 0))
        self.assertIn("s0 p99 10.0 ms", lab.run_line(m))

    def test_one_second_of_load(self):
        m = lab.run_metrics(self.run_dir({**RUN, "load": {"p99_ms": 12.0, "errors": 0}}, seconds=1))
        self.assertIsNone(m["p99_s1_5"])

    def test_load_without_its_csv_is_an_error(self):
        with self.assertRaises(FileNotFoundError):
            lab.run_metrics(self.run_dir({**RUN, "load": {"p99_ms": 12.0, "errors": 0}}))

    def test_unreadable_results_stop_the_session(self):
        d = self.run_dir({**RUN, "load": {"p99_ms": 12.0, "errors": 0}})
        with mock.patch.object(lab, "rel", str), self.assertRaises(SystemExit) as e:
            lab.read_metrics(d)
        self.assertEqual(e.exception.code, 2)

    def test_report_without_load(self):
        self.run_dir(RUN)
        self.manifest(0)
        text = lab.write_report(self.session).read_text(encoding="utf-8")
        self.assertIn("- load: none (--duration-s 0", text)
        self.assertIn("| plain | 1 | 1362 | 69.9 | – |", text)
        self.assertNotIn("curves.csv", text)
        self.assertNotIn("- settle =", text)
        self.assertFalse((self.session / "curves.csv").exists())


class Estimate(unittest.TestCase):
    def test_text(self):
        self.assertEqual(lab.estimate_text(10, 60), "~15 min")
        self.assertEqual(lab.estimate_text(10, 0), "~2 min")
        self.assertEqual(lab.estimate_text(1, 0), "~1 min")


class FailedRuns(unittest.TestCase):
    def test_every_config_gets_a_second_try(self):
        self.assertFalse(lab.nothing_works(1, 1, 1))  # one config: its first failure can be chance
        self.assertFalse(lab.nothing_works(1, 2, 2))
        self.assertTrue(lab.nothing_works(2, 2, 4))
        self.assertFalse(lab.nothing_works(2, 2, 3))  # something worked once: go on
        self.assertFalse(lab.nothing_works(4, 2, 4))

    def test_exit_status(self):
        lab.stop_if_failed(0, 10, 10)
        for failed, done in ((1, 10), (2, 2)):
            with self.assertRaises(SystemExit) as e:
                lab.stop_if_failed(failed, done, 10)
            self.assertEqual(e.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
