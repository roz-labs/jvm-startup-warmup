"""
Database backends for lab.py (Lab path only: databases lab.py creates and owns).

Two backends, the same interface:
  postgres  Postgres in a local container (Docker / colima / Docker Desktop)
  h2        H2 as a TCP server in its own JVM (no Docker; files under <artifacts>/db/h2)

The backend is picked once per copy of the skill folder and saved (<artifacts>/db/choice.json):
  --db <name>  > saved choice  > postgres if a Docker daemon answers  > h2
How it was picked is a fact written to the session manifest. Runs on different backends
are not comparable; the backend is part of every trained artifact's recipe.

All SQL goes through scripts/java/DbTool.java with the JDBC driver taken from the
application's own jar, so no database client is needed on the machine.
"""
import json
import shutil
import socket
import subprocess
import time
import zipfile
from pathlib import Path

import proc as proc_util

HERE = Path(__file__).resolve().parent
NAMES = ("postgres", "h2")


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", **kw)


def docker_state():
    """Fact for the choice: 'reachable' | 'not found' | 'daemon not reachable' | 'daemon runs <os> containers'."""
    if not shutil.which("docker"):
        return "not found"
    p = _run(["docker", "info", "--format", "{{.OSType}}"])
    if p.returncode != 0:
        return "daemon not reachable"
    ostype = p.stdout.strip()
    return "reachable" if ostype == "linux" else f"daemon runs {ostype or 'unknown'} containers"  # postgres image is linux


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_open(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


class Db:
    """Common part: JDBC through DbTool, driver jar from the app's fat jar."""

    name = "?"

    def __init__(self, target, lab_dir, app_jar, log):
        self.T, self.cfg, self.lab, self.app_jar, self.log = target, target["db"], Path(lab_dir), Path(app_jar), log
        self.cfgb = self.cfg["backends"][self.name]
        self.dir = self.lab / "db" / self.name

    # -- jars
    def driver_jar(self):
        """The driver jar inside the app jar (BOOT-INF/lib), extracted once next to the database files."""
        pat = self.cfgb["driver_jar"]  # prefix, e.g. "postgresql-" or "h2-"
        with zipfile.ZipFile(self.app_jar) as z:
            names = [n for n in z.namelist() if n.startswith("BOOT-INF/lib/" + pat) and n.endswith(".jar")]
            if len(names) != 1:
                raise RuntimeError(f"{self.app_jar.name}: expected one BOOT-INF/lib/{pat}*.jar, found {names}")
            out = self.dir / "driver" / Path(names[0]).name
            if not out.exists():
                shutil.rmtree(out.parent, ignore_errors=True)
                out.parent.mkdir(parents=True)
                out.write_bytes(z.read(names[0]))
        return out

    def tool_dir(self):
        out = self.lab / "tools"
        src = HERE / "java" / "DbTool.java"
        cls = out / "DbTool.class"
        if not cls.exists() or cls.stat().st_mtime < src.stat().st_mtime:
            out.mkdir(parents=True, exist_ok=True)
            p = _run(["javac", "--release", "21", "-d", str(out), str(src)])  # see bench.compile_loadgen
            if p.returncode != 0:
                raise RuntimeError("javac DbTool failed:\n" + p.stderr)
        return out

    def sql(self, *statements, db=None):
        url = self.url(db or self.admin_db())
        cp = str(self.tool_dir()) + (";" if proc_util.WINDOWS else ":") + str(self.driver_jar())
        p = _run(["java", "-cp", cp, "DbTool", url, self.cfg["user"], self.cfg["password"], *statements])
        if p.returncode != 0:
            raise RuntimeError(f"SQL failed on {url}: {p.stderr.strip()[-800:]}\n  statements: {statements}")
        return p.stdout.strip()

    # -- what the app sees
    def env(self, name):
        vals = {"url": self.url(name), "user": self.cfg["user"], "password": self.cfg["password"], "kind": self.name}
        return {k: v.format(**vals) for k, v in self.cfg["env"].items()}

    def recipe(self):
        """Goes into the template artifact's recipe, so trained caches follow the backend
        (the driver version is already in the app jar's stamp, which the template depends on)."""
        return {"backend": self.name, **self.recipe_extra()}

    def driver_jar_name(self):
        with zipfile.ZipFile(self.app_jar) as z:
            pat = "BOOT-INF/lib/" + self.cfgb["driver_jar"]
            return next((Path(n).name for n in z.namelist() if n.startswith(pat)), None)

    def recipe_extra(self):
        return {}

    def close(self):
        pass


class Postgres(Db):
    name = "postgres"

    def url(self, name):
        return f"jdbc:postgresql://127.0.0.1:{self.cfgb['port']}/{name}"

    def admin_db(self):
        return "postgres"

    def recipe_extra(self):
        return {"image": self.cfgb["image"]}

    def docker(self, *args, check=True):
        p = _run(["docker", *args])
        if check and p.returncode != 0:
            raise RuntimeError(f"docker {' '.join(args)} failed: {p.stderr.strip()[-500:]}")
        return p

    def running(self):
        if not shutil.which("docker"):
            return False
        p = self.docker("inspect", "-f", "{{.State.Running}}", self.cfgb["container"], check=False)
        return p.returncode == 0 and p.stdout.strip() == "true"

    def ensure(self):
        state = docker_state()
        if state != "reachable":
            raise RuntimeError(f"database backend postgres needs Docker, but docker {state} (--db h2 runs without Docker)")
        b, c = self.cfgb, self.cfg
        if self.docker("inspect", b["container"], check=False).returncode != 0:
            self.log(f"starting Postgres container {b['container']} ({b['image']}) on 127.0.0.1:{b['port']}")
            self.docker("run", "-d", "--name", b["container"], "-e", f"POSTGRES_USER={c['user']}",
                        "-e", f"POSTGRES_PASSWORD={c['password']}", "-e", "POSTGRES_DB=postgres",
                        "-p", f"127.0.0.1:{b['port']}:5432", b["image"])
        elif not self.running():
            self.docker("start", b["container"])
        for _ in range(120):
            if self.docker("exec", b["container"], "pg_isready", "-U", c["user"], "-h", "127.0.0.1",
                           check=False).returncode == 0:
                try:
                    self.sql("select 1")
                    return
                except RuntimeError:
                    pass
            time.sleep(0.5)
        raise RuntimeError("Postgres did not become ready")

    def exists(self, name):
        if not self.running() or not self.app_jar.exists():
            return False
        return self.sql(f"select 1 from pg_database where datname = '{name}'") == "1"

    def create_empty(self, name):
        self.sql(f"drop database if exists {name} with (force)", f"create database {name}")

    def reset(self, name):
        """Fresh copy of the template: same rows, same sequences, same statistics."""
        self.sql(f"drop database if exists {name} with (force)",
                 f"create database {name} template {self.cfg['template']}")

    def analyze(self, name):
        self.sql("vacuum analyze", db=name)

    def facts(self):
        return {"backend": self.name, "server": self.sql("show server_version"), "image": self.cfgb["image"],
                "where": "container", "docker_cpus": self.docker("info", "--format", "{{.NCPU}}").stdout.strip()}


class H2(Db):
    """H2 TCP server in its own JVM: the database is outside the measured process, as a real one is."""
    name = "h2"

    def __init__(self, *a):
        super().__init__(*a)
        self.proc = None
        self.port = self.cfgb["port"]

    def url(self, name):
        return f"jdbc:h2:tcp://127.0.0.1:{self.port}/{name}"

    def admin_db(self):
        return self.cfg["template"]

    def file(self, name):
        return self.dir / "data" / f"{name}.mv.db"

    def ensure(self):
        """This session's own server. Whatever already answers on the port is not used: it can be another program, or
        an H2 server that serves the files of another copy of this folder."""
        if self.proc and self.proc.poll() is None:
            return
        if _port_open(self.port):
            taken, self.port = self.port, _free_port()
            self.log(f"port {taken} is in use by another program: the H2 server takes {self.port}")
        data = self.dir / "data"
        data.mkdir(parents=True, exist_ok=True)
        log = self.dir / "server.log"
        self.proc = subprocess.Popen(
            ["java", *self.cfgb.get("server_jvm_opts", []), "-cp", str(self.driver_jar()), "org.h2.tools.Server",
             "-tcp", "-tcpPort", str(self.port), "-baseDir", str(data), "-ifNotExists"],
            stdout=open(log, "wb"), stderr=subprocess.STDOUT, **proc_util.spawn_kwargs())
        self.log(f"started H2 server (TCP 127.0.0.1:{self.port}, files in {data})")
        for _ in range(100):
            if self.proc.poll() is not None:
                raise RuntimeError(f"H2 server exited ({self.proc.returncode}), see {log}")
            if _port_open(self.port):
                return
            time.sleep(0.1)
        raise RuntimeError(f"H2 server did not open its port, see {log}")

    def close(self):
        if self.proc:
            proc_util.stop(self.proc, grace_s=10)
            self.proc = None

    def exists(self, name):
        return self.file(name).exists()

    def _remove(self, name):
        for f in self.file(name).parent.glob(f"{name}.*.db"):
            f.unlink()  # fails on Windows if the database is still open: better than a silently stale copy

    def create_empty(self, name):
        self._remove(name)  # the next connection creates it (-ifNotExists)

    def reset(self, name):
        """Fresh copy of the template file. A database closes when its last connection closes,
        and every app/DbTool process has exited by now, so both files are closed."""
        self._remove(name)
        shutil.copy2(self.file(self.cfg["template"]), self.file(name))

    def analyze(self, name):
        self.sql("analyze", db=name)

    def facts(self):
        return {"backend": self.name, "server": self.sql("select h2version()"), "where": "separate JVM (H2 TCP server)",
                "driver": self.driver_jar_name()}


BACKENDS = {"postgres": Postgres, "h2": H2}


def choose(target, lab_dir, app_jar, log, flag=None, persist=True):
    """Return (backend, how). Saved with the artifacts, so a session never silently switches backends.
    persist=False (dry runs, list) decides the same way but writes nothing."""
    path = Path(lab_dir) / "db" / "choice.json"
    if flag:
        name, how = flag, "--db"
    elif path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        name, how = saved["backend"], f"saved {saved['chosen']} ({saved['how']})"
    else:
        state = docker_state()
        name = "postgres" if state == "reachable" else "h2"
        how = f"auto: docker {state}"
    if name not in BACKENDS:
        raise RuntimeError(f"unknown database backend {name!r} (known: {', '.join(BACKENDS)})")
    if persist and (flag or not path.exists()):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"backend": name, "how": how,
                                    "chosen": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=2), encoding="utf-8")
    return BACKENDS[name](target, lab_dir, app_jar, log), how
