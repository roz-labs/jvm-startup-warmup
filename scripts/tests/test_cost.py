"""
Run kind and cost fields of a lab.py session (manifest run_kind, configs[].cost, report "Cost" table).

  python3 -m unittest discover -s scripts/tests -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import diagnose  # noqa: E402
import lab  # noqa: E402


def art(d, kind, name, size, stamp):
    p = d / name
    if kind == "ext":
        p.mkdir()
        (p / "app.jar").write_bytes(b"x" * size)
        (p / "lib.jar").write_bytes(b"x" * size)
        p = p / "app.jar"
    else:
        p.write_bytes(b"x" * size)
    sp = p.with_name(p.name + ".stamp.json")
    if stamp is not None:
        sp.write_text(json.dumps(stamp), encoding="utf-8")
    return SimpleNamespace(kind=kind, path=p, stamp_path=sp)


class Cost(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.d = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def test_art_cost_from_stamp(self):
        a = art(self.d, "aot", "c.aot", 2_500_000, {"built": "2026-12-21T10:00:05", "build_s": 31.2})
        self.assertEqual(lab.art_cost(a, "2026-12-21T10:00:00"),
                         {"kind": "aot", "build_s": 31.2, "built": "2026-12-21T10:00:05",
                          "built_this_session": True, "size_mb": 2.5})
        self.assertFalse(lab.art_cost(a, "2026-12-21T11:00:00")["built_this_session"])

    def test_ext_size_is_the_folder(self):
        a = art(self.d, "ext", "ext", 1_000_000, {"built": "2026-12-20T09:00:00", "build_s": 1.0})
        self.assertEqual(lab.art_cost(a, "2026-12-21T10:00:00")["size_mb"], 2.0)

    def test_no_stamp(self):
        a = art(self.d, "jar", "a.jar", 10, None)
        self.assertEqual(lab.art_cost(a, "x"), {"kind": "jar", "recorded": False})

    def test_cells_and_table(self):
        c = {"name": "aot-trained", "cost": {
            "jar:plain": {"kind": "jar", "build_s": 20.0, "built_this_session": False},
            "ext:plain": {"kind": "ext", "build_s": 1.5, "built_this_session": False},
            "aot:plain:60": {"kind": "aot", "build_s": 75.0, "size_mb": 81.0, "built_this_session": True}}}
        self.assertEqual(lab.cost_cells(c), (81.0, 75.0, 21.5, "aot"))
        plain = {"name": "plain", "cost": {"jar:plain": {"kind": "jar", "build_s": 20.0, "built_this_session": False}}}
        self.assertEqual(lab.cost_cells(plain), (None, None, 20.0, "no (reused)"))
        old = {"name": "old"}
        table = "\n".join(lab.cost_table({"configs": [c, plain, old]}))
        self.assertIn("| aot-trained | 81 | 75 | 21.5 | aot |", table)
        self.assertIn("| plain | – | – | 20 | no (reused) |", table)
        self.assertIn("| old | (not recorded)", table)
        self.assertEqual(diagnose.cache_mb(c), 81.0)
        self.assertIsNone(diagnose.cache_mb(old))

    def test_provided_cache_cost(self):
        p = self.d / "given.aot"
        p.write_bytes(b"y" * 3_000_000)
        a = SimpleNamespace(kind="provided", path=p, stamp_path=p.with_name("given.aot.stamp.json"))
        got = lab.art_cost(a, "2026-12-21T10:00:00")
        self.assertEqual((got["kind"], got["size_mb"], got["built_this_session"]), ("provided", 3.0, False))
        self.assertEqual(len(got["sha256"]), 64)
        self.assertNotIn("build_s", got)  # not trained here: no training time to report
        c = {"name": "aot-provided", "cost": {
            "ext:plain": {"kind": "ext", "build_s": 1.5, "built_this_session": False},
            "provided:plain": got}}
        self.assertEqual(lab.cost_cells(c), (3.0, None, 1.5, "cache provided (not built here)"))
        self.assertIn("| aot-provided | 3 | – | 1.5 | cache provided (not built here) |",
                      "\n".join(lab.cost_table({"configs": [c]})))

    def test_run_kind(self):
        self.assertEqual(lab.run_kind({"run_kind": "diagnose"}), "diagnose")
        self.assertEqual(lab.run_kind({"kind": "diagnosis"}), "diagnose")  # PR 12 sessions
        self.assertEqual(lab.run_kind({}), "measure")  # sessions before run_kind


if __name__ == "__main__":
    unittest.main()
