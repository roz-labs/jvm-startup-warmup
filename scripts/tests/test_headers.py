"""
${NAME} in the headers and launch settings of a lab-target.json: from the environment to the application, and never
into a file.
A small HTTP server stands in for the application; the load generator is the real one (needs a JDK).

  python3 -m unittest discover -s scripts/tests -v
"""
import base64
import contextlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bench  # noqa: E402
import diagnose  # noqa: E402
import lab  # noqa: E402
import summary  # noqa: E402
import targetfile  # noqa: E402

SECRET = "s3cr$t\\1"  # characters a regular expression replacement would change


class App(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # connections are reused, as with a real application
    seen = []

    def do_GET(self):
        self.seen.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Tenant")))
        ok = self.headers.get("Authorization") == f"Bearer {SECRET}"
        self.send_response(302 if self.path == "/page" else 200 if ok else 401)
        if self.path == "/page":
            self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    # The load generator sends its first requests in a burst. With Python's default queue of 5 Windows refuses the
    # connections that do not fit (Linux lets the client try again).
    request_queue_size = 128


class Headers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"SVC_TOKEN": SECRET})
        env.start()
        self.addCleanup(env.stop)
        App.seen.clear()
        self.server = Server(("127.0.0.1", 0), App)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def target(self, **raw):
        f = self.d / "lab-target.json"
        f.write_text(json.dumps({"name": "svc", "jar": "app.jar", "ready": "/health", "first_request": "/a",
                                 "headers": {"Authorization": "Bearer ${SVC_TOKEN}", "X-Tenant": "acme"},
                                 "requests": [{"path": "/a"}, {"path": "/b", "headers": {"x-tenant": "other"}}],
                                 **raw}), encoding="utf-8")
        return targetfile.load(f)

    def test_a_request_adds_to_the_common_headers_or_replaces_one(self):
        a, b = self.target()["requests"]
        self.assertEqual(a["headers"], {"Authorization": "Bearer ${SVC_TOKEN}", "X-Tenant": "acme"})
        self.assertEqual(b["headers"], {"Authorization": "Bearer ${SVC_TOKEN}", "x-tenant": "other"})

    def test_invalid_headers(self):
        for bad in ({"A": 1}, ["A"], {"A b": "x"}, {"A": "x\ny"}, {"Content-Type": "text/plain"}):
            with self.assertRaises(targetfile.TargetError, msg=bad):
                self.target(headers=bad)

    def test_the_value_is_in_no_file_and_no_plan(self):
        T = self.target()
        tsv = targetfile.requests_tsv(T["requests"])
        written = tsv + "".join(base64.b64decode(line.split("\t")[5]).decode() for line in tsv.splitlines()[1:])
        facts = targetfile.load_facts(T["requests"])
        text = summary.headers_text(facts["headers"])
        self.assertEqual(text, "Authorization (from the environment: SVC_TOKEN), X-Tenant (value in the target file), "
                               "x-tenant (value in the target file)")
        self.assertIn("${SVC_TOKEN}", written)
        self.assertNotIn(SECRET, written + json.dumps(facts) + text)

    def test_a_token_that_is_not_set_stops_before_anything_runs(self):
        T = self.target()
        self.assertEqual(targetfile.missing_env(T), [])
        os.environ["SVC_TOKEN"] = ""
        self.assertEqual(targetfile.missing_env(T), ["SVC_TOKEN"])
        with mock.patch.object(lab, "T", T), self.assertRaises(SystemExit):
            lab.need_env()

    def test_first_request(self):
        headers = targetfile.resolved(self.target()["headers"])
        self.assertEqual(bench.http_get(self.url + "/a", headers=headers)[0], 200)
        self.assertEqual(bench.http_get(self.url + "/a")[0], 401)
        self.assertEqual(bench.http_get(self.url + "/page", headers=headers, follow=False)[0], 302)
        self.assertEqual(App.seen[0], ("/a", f"Bearer {SECRET}", "acme"))

    @unittest.skipUnless(shutil.which("javac"), "needs a JDK")
    def test_load(self):
        bench.compile_loadgen()
        T = self.target(requests=[{"path": "/a", "weight": 5}, {"path": "/page"}])
        tsv = self.d / "requests.tsv"
        tsv.write_text(targetfile.requests_tsv(T["requests"]), encoding="utf-8")

        def load(**env):
            return subprocess.run(["java", "-cp", str(bench.LOADGEN_OUT), "LoadGen", "--url", self.url, "--requests",
                                   str(tsv), "--duration-s", "1", "--rate", "100", "--out", str(self.d / "o.csv")],
                                  capture_output=True, text=True, env={**os.environ, **env})
        r = bench.load_result(load().stdout)
        self.assertEqual((r["requests"], r["errors"], set(r["answers"])), (100, 0, {"HTTP 200", "HTTP 302"}))
        self.assertIn(f"Bearer {SECRET}", {auth for _, auth, _ in App.seen})
        self.assertGreater(bench.load_result(load(SVC_TOKEN="old").stdout)["answers"]["HTTP 401"], 0)
        tsv.write_text(targetfile.requests_tsv(self.target()["requests"]), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "every request of the load failed: 100 of 100 .*HTTP 401: 100"):
            bench.load_result(load(SVC_TOKEN="old").stdout)
        os.environ.pop("SVC_TOKEN")
        self.assertIn("SVC_TOKEN is not set", load().stderr)

    def test_failed_training_requests_are_in_the_summary(self):
        cost = {"aot": {"kind": "aot", "build_s": 70, "train_load": {
            "requests": 100, "errors": 40, "answers": {"HTTP 200": 60, "HTTP 401": 40}}}}
        self.assertIn("40 of 100 training requests failed: HTTP 200: 60, HTTP 401: 40", summary.cache_text({"cost": cost}))

    def test_launch_values_are_filled_in_only_at_the_start(self):
        T = self.target(launch={"jvm_opts": ["-Dpw=${SVC_TOKEN}", "-Dspring=${SVC_TOKEN:x}${a.b}"], "args": ["--p=${ARG_PW}"],
                                "env": {"E": "${ENV_PW}"}})
        self.assertEqual(targetfile.missing_env(T), ["ARG_PW", "ENV_PW"])
        os.environ.update(ARG_PW="1", ENV_PW="2")  # setUp restores the environment
        with mock.patch.object(lab, "T", T):
            cmd = lab.app_cmd([], "app.jar", [], {"port": 1})
            self.assertIn("-Dpw=${SVC_TOKEN}", cmd)
            self.assertEqual(lab.app_env({"port": 1})["E"], "2")
            out = io.StringIO()
            with mock.patch.object(lab, "plan_facts"), mock.patch.object(lab.plan, "lines", return_value=[]), \
                    contextlib.redirect_stdout(out):
                lab.print_plan(mock.Mock(cmd="run"), [], None, 1, 0, [("plain", cmd)])
            self.assertIn("environment: E=${ENV_PW}", out.getvalue())
            self.assertNotIn(SECRET, out.getvalue())
        started = targetfile.expand_all(cmd)
        self.assertIn(f"-Dpw={SECRET}", started)
        self.assertIn("-Dspring=${SVC_TOKEN:x}${a.b}", started, "Spring's own placeholders stay")

    def test_the_jvm_s_own_records_of_the_command_line(self):
        log = self.d / "train.log"
        log.write_text(f"a\nPicked up JAVA_TOOL_OPTIONS: -Dpw={SECRET} -XX:AOTMode=create\nb\n", encoding="utf-8")
        lab.remove_options_line(log)
        self.assertEqual(log.read_text(encoding="utf-8").split("\n")[::2], ["a", "b"])
        self.assertNotIn(SECRET, log.read_text(encoding="utf-8"))
        comp = self.d / diagnose.COMP_LOG
        comp.write_text(f"<x>\n<vm_arguments>\n<args>\n-Dpw={SECRET}\n</vm_arguments>\n<task/>\n", encoding="utf-8")
        self.assertEqual(diagnose.remove_private(self.d), {diagnose.COMP_LOG: "removed"})
        self.assertEqual(comp.read_text(encoding="utf-8").split(), ["<x>", "<vm_arguments>", "</vm_arguments>", "<task/>"])

    def test_a_secret_that_is_left_in_a_record_is_named(self):
        comp = self.d / diagnose.COMP_LOG
        comp.write_text(f"<vm_arguments>\n-Dpw={SECRET}\n</vm_arguments>\n<new_element pw='{SECRET}'/>\n", encoding="utf-8")
        how = diagnose.remove_private(self.d, {"SVC_TOKEN": SECRET, "OTHER": "not-in-the-file"})[diagnose.COMP_LOG]
        self.assertEqual(how, "the text of ${SVC_TOKEN} is still in it")


if __name__ == "__main__":
    unittest.main()
