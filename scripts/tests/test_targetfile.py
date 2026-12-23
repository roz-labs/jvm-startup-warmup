"""
lab-target.json (scripts/targetfile.py) and how lab.py starts a project target.
Nothing is built or started here.

  python3 -m unittest discover -s scripts/tests -v
"""
import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lab  # noqa: E402
import targetfile  # noqa: E402

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "spring-petclinic" / "lab-target.json"


class File(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, **raw):
        base = {"name": "svc", "jar": "app.jar", "ready": "/actuator/health", "first_request": "/a",
                "requests": [{"path": "/a"}]}
        base.update(raw)
        f = self.d / "lab-target.json"
        f.write_text(json.dumps({k: v for k, v in base.items() if v is not None}), encoding="utf-8")
        return f

    def test_example_loads(self):
        T = targetfile.load(EXAMPLE)
        self.assertEqual(T["kind"], "project")
        self.assertEqual(list(T["build"]["variants"]), ["plain"])
        self.assertEqual(T["port_arg"], "--server.port={port}")
        self.assertTrue(any(r["write"] for r in T["requests"]))

    def test_write_must_be_marked(self):
        f = self.write(requests=[{"method": "POST", "path": "/orders"}])
        with self.assertRaisesRegex(targetfile.TargetError, "write"):
            targetfile.load(f)
        T = targetfile.load(self.write(requests=[{"method": "post", "path": "/orders", "write": True}]))
        self.assertEqual(T["requests"][0]["method"], "POST")

    def test_build_or_jar(self):
        with self.assertRaisesRegex(targetfile.TargetError, "exactly one"):
            targetfile.load(self.write(build={"cmd": ["x"], "output": "y.jar"}))
        with self.assertRaisesRegex(targetfile.TargetError, "exactly one"):
            targetfile.load(self.write(jar=None))

    def test_unknown_and_required_fields(self):
        with self.assertRaisesRegex(targetfile.TargetError, "unknown field"):
            targetfile.load(self.write(databse="x"))
        with self.assertRaisesRegex(targetfile.TargetError, "'ready' is required"):
            targetfile.load(self.write(ready=None))

    def test_requests_may_be_left_out(self):
        for value in (None, []):
            T = targetfile.load(self.write(requests=value))
            self.assertEqual(T["requests"], [])
        self.assertEqual(targetfile.load_facts([])["write_share"], 0.0)

    def test_artifacts_default_follows_build_tool(self):
        self.assertEqual(targetfile.load(self.write())["artifacts"], "target/aot-lab")
        T = targetfile.load(self.write(jar=None, build={"cmd": ["{gradlew}", "bootJar"], "output": "build/libs/*.jar"}))
        self.assertEqual(T["artifacts"], "build/aot-lab")

    def test_requests_tsv(self):
        reqs = targetfile._requests("t", [{"path": "/a", "weight": 2},
                                          {"method": "PUT", "path": "/b", "content_type": "application/json",
                                           "body": '{"x": "é"}', "write": True}])
        lines = targetfile.requests_tsv(reqs).splitlines()[1:]
        self.assertEqual(lines[0], "2\tGET\t/a\t-\t-")
        f = lines[1].split("\t")
        self.assertEqual(f[:4], ["1", "PUT", "/b", "application/json"])
        self.assertEqual(base64.b64decode(f[4]).decode("utf-8"), '{"x": "é"}')
        facts = targetfile.load_facts(reqs)
        self.assertTrue(facts["writes"])
        self.assertEqual(facts["write_share"], 0.333)


class Launch(unittest.TestCase):
    """The developer's own options are in every start: an AOT cache needs the same options in training and run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        f = d / "lab-target.json"
        f.write_text(json.dumps({
            "name": "svc", "jar": "app.jar", "ready": "http://127.0.0.1:{mgmt_port}/actuator/health/readiness",
            "first_request": "/a", "requests": [{"path": "/a"}],
            "management_port_arg": "--management.server.port={mgmt_port}",
            "launch": {"jvm_opts": ["--add-opens=java.base/java.lang=ALL-UNNAMED"],
                       "args": ["--spring.profiles.active=local"], "env": {"CONFIG_URL": "http://cfg:8888"}}}),
            encoding="utf-8")
        lab.use_target(str(f))
        lab.use_db()

    def tearDown(self):
        lab.UNAVAILABLE.clear()
        lab.use_target("bench-app")
        self.tmp.cleanup()

    def test_run_and_training_have_the_same_developer_options(self):
        cfg = lab.parse_config("aot-trained")
        run = lab.launch_cmd(cfg)
        train = lab.app_cmd(["-XX:AOTCacheOutput=x.aot"], "ext/app.jar", [], {"port": 1, "mgmt_port": 2})
        for cmd in (run, train):
            self.assertEqual(cmd[1], "--add-opens=java.base/java.lang=ALL-UNNAMED")
            self.assertIn("--spring.profiles.active=local", cmd)
        self.assertEqual(run[-2:], ["--server.port={port}", "--management.server.port={mgmt_port}"])
        self.assertEqual(train[-2:], ["--server.port=1", "--management.server.port=2"])

    def test_ready_url_and_env(self):
        ports = {"port": 1, "mgmt_port": 2}
        self.assertEqual(lab.ready_url(ports), "http://127.0.0.1:2/actuator/health/readiness")
        env = lab.app_env(ports, "run_db")
        self.assertEqual(env["CONFIG_URL"], "http://cfg:8888")
        self.assertNotIn("port_env", lab.T)  # the port goes in as an argument, not an environment variable

    def test_no_lab_database(self):
        self.assertIsNone(lab.DB)
        self.assertEqual([a.kind for a in lab.arts_for(lab.parse_config("aot-trained"))], ["jar", "ext", "aot"])

    def test_spring_aot_modes_left_out_without_their_build(self):
        kept = lab.available(lab.expand(list(lab.C.MODES), {}))
        self.assertNotIn("spring-aot", [c.name for c in kept])
        self.assertIn("spring-aot", lab.UNAVAILABLE)

    def test_without_requests_only_what_sends_no_load(self):
        plain, trained = lab.parse_config("plain"), lab.parse_config("aot-trained")
        self.assertIsNone(lab.missing_requests([plain, trained], 60))
        lab.T["requests"] = []
        self.assertIsNone(lab.missing_requests([plain, lab.parse_config("aot-cache")], 0))
        self.assertIn("--duration-s", lab.missing_requests([plain], 60))
        self.assertIn("aot-trained", lab.missing_requests([plain, trained], 0))
        with self.assertRaisesRegex(RuntimeError, "no load to send"):  # never bench-app's own requests to a service
            lab.load_args()


if __name__ == "__main__":
    unittest.main()
