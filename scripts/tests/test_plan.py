"""
The plan of a session (run/diagnose --dry-run).

  python3 -m unittest discover -s scripts/tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lab_config as C  # noqa: E402
import plan  # noqa: E402

AXES = {"warmup": 0, "compiler": "tiered", "profile": "on", "train": 60, "cpus": 0}


def art(kind, status="missing", variant="plain", train=None, last_s=None):
    return {"kind": kind, "variant": variant, "train": train, "status": status, "last_s": last_s,
            "last": "2026-12-22T01:12:50" if last_s else None}


def facts(**kw):
    return {"configs": [{"name": m, "mode": m, "axes": AXES} for m in ("plain", "aot-trained")], "runs": 5,
            "duration_s": 0, "rate": 200, "warm_s": 0, "load": {}, "estimate": "~2 min",
            "artifacts": [art("jar", last_s=19.6), art("ext", "fresh"), art("aot", train=60)],
            "machine": "Apple M1 with 8 CPUs, openjdk 25", "power": "AC", "loadavg1": 1.5,
            "database": "the application's own connection", "writes": "/x", "stops": [], "checked": ["no uncommitted source changes", "power source"], **kw}


class Plan(unittest.TestCase):
    def text(self, kind="run", **kw):
        return "\n".join(plan.lines(kind, facts(**kw), C.MODES))

    def test_durations_are_known_estimated_or_not_known(self):
        t = self.text()
        self.assertIn("| build the jar | 19.6 s when last done here (2026-12-22) |", t)
        self.assertIn("| make the AOT cache (trained with 60 s of load) | not known, more than 60 s |", t)
        self.assertIn("| 10 starts | ~2 min (this tool's estimate) |", t)
        self.assertIn("Already there and reused: extracted jar.", t)
        self.assertNotIn("| extract the jar |", t)

    def test_a_comparison_does_not_say_why(self):
        one = facts()["configs"][:1]
        for kind, configs, there in (("run", None, True), ("run", one, False), ("diagnose", None, False)):
            t = self.text(kind, **({"configs": configs} if configs else {}))
            self.assertEqual("- why one config is faster or slower than another" in t, there, (kind, configs))

    def test_training_without_load(self):
        t = self.text(artifacts=[art("aot", train="refresh"), art("jar", variant="saot")])
        self.assertIn("| make the AOT cache (trained by a start without requests) | not known |", t)
        self.assertIn("| build the jar (Spring AOT build) | not known |", t)

    def test_names_tell_artifacts_apart(self):
        arts = [art("aot", train=t, variant=v) for t in ("refresh", 10, 60) for v in ("plain", "saot")]
        arts += [{**art("aot", train=60), "cpus": 2}, art("cds"), art("jar"), art("jar", variant="saot")]
        self.assertEqual(len({plan.name(a, plan.STEPS) for a in arts}), len(arts))

    def test_load_and_its_requests(self):
        t = self.text(duration_s=60, warm_s=60, load={"requests": 15, "writes": False})
        self.assertIn("60 s of load at 200 requests/s after each start (15 requests from the target file, none marked "
                      "as a write)", t)
        self.assertIn("so that the load generator is warm | 60 s |", t)
        self.assertNotIn("(--duration-s 0)", t)
        self.assertIn("some of them marked as writes", self.text(duration_s=60, load={"requests": 2, "writes": True}))

    def test_what_would_stop_it(self):
        self.assertNotIn("Would stop", self.text())
        self.assertIn("- Checked, nothing that would stop it: no uncommitted source changes, power source", self.text())
        t = self.text(stops=["power source is battery"])
        self.assertIn("- power source is battery", t)
        self.assertNotIn("Checked, nothing", t)

    def test_diagnose_has_no_estimate(self):
        t = self.text("diagnose", duration_s=60)
        self.assertIn("| 2 starts | not known; 60 s of load in each |", t)
        self.assertNotIn("~2 min", t)
        self.assertIn("how long anything takes", t)

    def test_every_artifact_kind_has_a_name(self):
        for kind in ("jar", "ext", "cds", "aot", "db"):
            self.assertIn(kind, plan.STEPS)
            self.assertIn(kind, plan.THINGS)


if __name__ == "__main__":
    unittest.main()
