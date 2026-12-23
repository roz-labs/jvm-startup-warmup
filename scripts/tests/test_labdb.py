"""
How lab.py picks its database backend (scripts/labdb.py), without starting any database.

  python3 -m unittest discover -s scripts/tests -v
"""
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import labdb  # noqa: E402
from targets.bench_app import TARGET  # noqa: E402


def pick(lab, flag=None, persist=True, docker="reachable"):
    with mock.patch.object(labdb, "docker_state", return_value=docker):
        return labdb.choose(TARGET, lab, Path(lab) / "app.jar", lambda m: None, flag, persist)


class Choice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lab = Path(self.tmp.name)
        self.saved = self.lab / "db" / "choice.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_docker_answers_postgres(self):
        db, how = pick(self.lab)
        self.assertEqual((db.name, how), ("postgres", "auto: docker reachable"))

    def test_no_docker_h2(self):
        for state in ("not found", "daemon not reachable", "daemon runs windows containers"):
            db, how = pick(self.lab, persist=False, docker=state)
            self.assertEqual((db.name, how), ("h2", f"auto: docker {state}"))

    def test_choice_is_saved_and_kept(self):
        pick(self.lab, docker="not found")
        db, how = pick(self.lab, docker="reachable")  # Docker came later: the saved backend stays
        self.assertEqual(db.name, "h2")
        self.assertTrue(how.startswith("saved "))

    def test_flag_overrides_and_saves(self):
        pick(self.lab, docker="not found")
        db, how = pick(self.lab, flag="postgres", docker="not found")
        self.assertEqual((db.name, how), ("postgres", "--db"))
        self.assertEqual(json.loads(self.saved.read_text())["backend"], "postgres")

    def test_dry_run_writes_nothing(self):
        pick(self.lab, persist=False)
        self.assertFalse(self.saved.exists())

    def test_env_for_the_app(self):
        db, _ = pick(self.lab, flag="h2")
        env = db.env("bench")
        self.assertEqual(env["DB_URL"], f"jdbc:h2:tcp://127.0.0.1:{TARGET['db']['backends']['h2']['port']}/bench")
        self.assertEqual(db.recipe(), {"backend": "h2"})

    def test_h2_port_taken_by_another_program(self):
        with socket.socket() as other:  # answers on the port, but is no H2 server
            other.bind(("127.0.0.1", 0))
            other.listen()
            db, _ = pick(self.lab, flag="h2")
            db.port = taken = other.getsockname()[1]
            real = labdb._port_open
            with mock.patch.object(labdb, "_port_open", side_effect=lambda p: p != taken or real(p)), \
                    mock.patch.object(db, "driver_jar", return_value="h2.jar"), \
                    mock.patch.object(labdb.subprocess, "Popen") as popen:
                popen.return_value.poll.return_value = None
                db.ensure()
                db.ensure()  # the server of this session is running: no second one
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertNotEqual(db.port, taken)
        self.assertEqual(argv[argv.index("-tcpPort") + 1], str(db.port))
        self.assertIn(f":{db.port}/", db.env("bench")["DB_URL"])

    def test_postgres_recipe(self):
        pg, _ = pick(self.lab, flag="postgres")
        self.assertEqual(pg.recipe(), {"backend": "postgres", "image": TARGET["db"]["backends"]["postgres"]["image"]})


if __name__ == "__main__":
    unittest.main()
