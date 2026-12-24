"""
lab.py runs only the configs whose -XX options the JVM on PATH recognizes.
The JVM's answer is faked here, so the test means the same on every JDK.

  python3 -m unittest discover -s scripts/tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import doctor  # noqa: E402
import lab  # noqa: E402

AOT = {"AOTCache", "AOTCacheOutput", "AOTMode", "AOTReplayTraining"}
CDS = {"ArchiveClassesAtExit", "SharedArchiveFile"}
OTHER = {"TieredStopAtLevel", "UnlockDiagnosticVMOptions"}


class Gate(unittest.TestCase):
    def setUp(self):
        lab.use_target("bench-app")
        self.saved = doctor._flag_cache.copy()
        self.configs = lab.expand(list(lab.C.MODES), {"compiler": ["tiered", "c1"], "profile": ["on", "noprof"]})

    def tearDown(self):
        doctor._flag_cache.clear()
        doctor._flag_cache.update(self.saved)

    def fake_jvm(self, flags):
        doctor._flag_cache["java"] = {n: {"type": "bool", "value": "", "kind": "product"} for n in flags}

    def test_every_option_known_keeps_all(self):
        self.fake_jvm(AOT | CDS | OTHER)
        kept, missing = lab.supported_configs(self.configs, skip_unsupported=False)
        self.assertEqual([c.name for c in kept], [c.name for c in self.configs])
        self.assertEqual(missing, {})

    def test_jvm_without_aot_cache_stops_with_the_list(self):
        self.fake_jvm(CDS | OTHER)  # e.g. a JDK 21
        with self.assertRaises(SystemExit):
            lab.supported_configs(self.configs, skip_unsupported=False)

    def test_skip_unsupported_keeps_what_this_jvm_can_run(self):
        self.fake_jvm(CDS | OTHER)
        kept, missing = lab.supported_configs(self.configs, skip_unsupported=True)
        modes = {c.mode for c in kept}
        self.assertEqual(modes, {"plain", "extracted", "appcds", "spring-aot", "saot-appcds"})
        self.assertTrue(all(lab.C.MODES[lab.parse_config(n).mode].get("cache") in ("aot", "provided") for n in missing))
        self.assertIn("AOTCacheOutput", missing["aot-trained"])  # training flag counts, not only the launch flag

    def test_c1_axis_needs_its_flag_too(self):
        self.fake_jvm(AOT | CDS | {"UnlockDiagnosticVMOptions"})
        kept, missing = lab.supported_configs(self.configs, skip_unsupported=True)
        self.assertTrue(missing and all(n.endswith("+c1") or "+c1+" in n for n in missing))
        self.assertTrue(all(v == ["TieredStopAtLevel"] for v in missing.values()))
        self.assertEqual({c.name for c in kept}, {c.name for c in self.configs} - set(missing))

    def test_configs_without_xx_options_always_run(self):
        self.fake_jvm(set())
        kept, _ = lab.supported_configs(self.configs, skip_unsupported=True)
        self.assertEqual({c.name for c in kept}, {"plain", "extracted", "spring-aot"})

    def test_nothing_left_stops(self):
        self.fake_jvm(set())
        with self.assertRaises(SystemExit):
            lab.supported_configs([lab.parse_config("aot-cache")], skip_unsupported=True)


class Provided(unittest.TestCase):
    """aot-provided runs only with --cache (a cache made elsewhere); without it it is left out, with the reason."""
    def setUp(self):
        lab.use_target("bench-app")
        lab.UNAVAILABLE.clear()
        self.saved = lab.PROVIDED

    def tearDown(self):
        lab.PROVIDED = self.saved
        lab.UNAVAILABLE.clear()

    def test_left_out_without_cache(self):
        lab.PROVIDED = None
        kept = lab.available(lab.expand(["plain", "aot-provided"], {}))
        self.assertEqual([c.mode for c in kept], ["plain"])
        self.assertIn("needs --cache", lab.UNAVAILABLE["aot-provided"])

    def test_kept_with_cache(self):
        lab.PROVIDED = "/tmp/some.aot"
        kept = lab.available(lab.expand(["plain", "aot-provided"], {}))
        self.assertEqual([c.mode for c in kept], ["plain", "aot-provided"])
        self.assertEqual(lab.UNAVAILABLE, {})


if __name__ == "__main__":
    unittest.main()
