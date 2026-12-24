#!/usr/bin/env python3
"""
lab.py: deterministic build + measurement driver for JVM startup experiments.

Everything that decides *what* runs lives in scripts/lab_config.py (modes, axes,
metrics); everything about the application itself lives in its target profile,
scripts/targets/<name>.py (default: bench-app). This script only builds artifacts,
runs the cross product of the selected configs in rotating order, and writes an
easy-to-read report.

  python3 scripts/lab.py list [--target bench-app]
  python3 scripts/lab.py build  --mode saot-trained --train 10,60
  python3 scripts/lab.py run    --mode plain,saot-trained --warmup 0,300 --runs 5 --label c300 \\
                                --expect "saot-trained+w300 vs saot-trained: s0_p99 <= -30%" [--dry-run]
  python3 scripts/lab.py diagnose --mode plain,aot-trained [--label x]   (counts, no timings; see diagnose.py)
  python3 scripts/lab.py report results/lab/<session> [--expect ...]
  python3 scripts/lab.py doctor --jar app.jar [--cmd "java ... -jar app.jar"] [--env]   (facts, nothing runs)

Targets (--target): bench-app (default, the sample app in assets/bench-app/), or the
path of a service's lab-target.json (its own project; see references/HARNESS.md).

Database: only bench-app has one that lab.py manages (--db postgres|h2). Default: the
saved choice, else Postgres in a container if Docker answers, else an H2 server in a
separate JVM. Docker is never required. A lab-target.json app connects with its own
configuration; lab.py never touches that database.

Output: run and diagnose create a session folder and log its path ("session ..."):
report.md (starts with the summary that run and report print), manifest.json (machine, JDK, commands, facts) and the raw
data next to them. bench-app: results/lab/<time>-<label>/ (diagnose: <time>-diag-<label>/);
lab-target.json: a results/ folder under the artifact folder in the service's directory.

One build/run/diagnose at a time per machine (an OS file lock): a second one stops
with an error naming the session that holds the lock. Exit status: 0 done, 2 error
(the message starts with ERROR:). run keeps the CPUs busy; --dry-run prints the plan,
with the durations that are known, without building or running anything.

Artifacts (jars, extracted layouts, CDS archives, AOT caches) are kept in the
target's artifact folder (bench-app: assets/bench-app/target/lab/<plain|saot>/) with a .stamp.json
fingerprint (source tree, JDK, recipe). A fresh stamp means the artifact is reused;
anything else rebuilds it.
"""
import argparse
import csv
import datetime as dt
import hashlib
import importlib.util
import itertools
import json
import os
import platform
import re
import shutil
import signal
import statistics as st
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench  # noqa: E402  (one_run, http_get, free_port, compile_loadgen)
import buildtool  # noqa: E402  (which Maven, which JDK a jar is built with)
import cachecheck  # noqa: E402  (doctor --cache: ask the JVM whether a command can use a cache)
import diagnose  # noqa: E402  (lab.py diagnose: diagnostic options, the run, facts from the logs)
import doctor  # noqa: E402  (jvm_flags, xx_names: what the JVM on PATH recognizes)
import lab_config as C  # noqa: E402
import proc as proc_util  # noqa: E402  (start/stop, host state per OS)
import plan  # noqa: E402  (what a session would do: run/diagnose --dry-run)
import summary  # noqa: E402  (the report's first section, printed by run and report)
import labdb  # noqa: E402  (database backends: postgres in a container, h2 server)
import targetfile  # noqa: E402  (lab-target.json: a service team's own app)

ROOT = bench.ROOT
RESULTS = ROOT / "results" / "lab"
TARGETS = Path(__file__).resolve().parent / "targets"
DEFAULT_TARGET = "bench-app"
TARGET_HELP = "bench-app (default), a profile name in scripts/targets/, a .py profile, or a lab-target.json"
EXPECT_RE = re.compile(r"^\s*(\S+)\s+vs\s+(\S+)\s*:\s*(\w+)\s*(<=|>=|<|>)\s*([+-]?[\d.]+)\s*(%?)\s*$")


def log(msg):
    print(f"[lab {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg):
    log("ERROR: " + msg)
    sys.exit(2)


def sh(cmd, cpus=None, **kw):
    """Run argv (never through a shell), raise with the tail of the output on failure. cpus: see proc.popen."""
    p = proc_util.run(cmd, cpus, capture_output=True, text=True, errors="replace", **kw)
    if p.returncode != 0:
        tail = "\n".join((p.stdout + p.stderr).strip().splitlines()[-15:])
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(map(str, cmd))}\n{tail}")
    return p


# --------------------------------------------------------------------------- target profile

def load_target(ref):
    """'bench-app' -> scripts/targets/bench_app.py; a path to a .py file is loaded as is;
    a path to a .json file is a service's lab-target.json (see targetfile.py)."""
    if ref.endswith(".json"):
        try:
            return targetfile.load(ref)
        except targetfile.TargetError as e:
            die(str(e))
    path = Path(ref) if ref.endswith(".py") else TARGETS / (ref.replace("-", "_") + ".py")
    if not path.is_file():
        known = sorted(p.stem.replace("_", "-") for p in TARGETS.glob("*.py"))
        die(f"target {ref!r}: no profile at {path}; known: {', '.join(known)}")
    spec = importlib.util.spec_from_file_location(f"lab_target_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.TARGET


T = None  # the target profile of this invocation (use_target)


def use_target(ref):
    global T
    T = load_target(ref)
    return T


def troot():
    """The target's root folder: this repository for bench-app, the service's folder for a lab-target.json."""
    return T.get("_root", ROOT)


def lab_dir():
    return troot() / T["artifacts"]


def results_dir():
    return RESULTS if T.get("kind") != "project" else lab_dir() / "results"


def rel(p):
    """Path as shown and passed to the app: relative to the target root (the apps run there)."""
    return Path(p).relative_to(troot())


_CPU = {}


def cpu_limit(n):
    """proc.cpu_limit for the --cpus axis value n (None for 0); stops with the reason if this machine cannot.

    Bound by affinity, a JVM may still report every CPU of the machine (measured on Windows with JDK 25: it reads
    job objects, not the process affinity mask). That is asked, not assumed: if a JVM bound to n CPUs reports
    another number, -XX:ActiveProcessorCount=n is added too, so it sizes its threads as it would under a limit
    it can see, and what it reported bound alone stays in the facts."""
    if n not in _CPU:
        try:
            lim = proc_util.cpu_limit(n)
        except ValueError as e:
            die(f"--cpus {n}: {e}")
        if lim and lim["mechanism"] == "affinity":
            seen = proc_util.jvm_sees(lim)
            lim["jvm_sees_affinity_only"] = seen
            if seen != n:
                lim["mechanism"] = "affinity+jvm_flag"
                lim["jvm_flags"] = [f"-XX:ActiveProcessorCount={n}"]
        _CPU[n] = lim
    return _CPU[n]


def cpu_flags(n):
    lim = cpu_limit(n)
    return lim["jvm_flags"] if lim else []


def cpu_facts(configs):
    """Per --cpus value of this session: how the limit is applied and what a JVM started that way sees."""
    out = {}
    for n in sorted({c.values["cpus"] for c in configs if c.values["cpus"]}):
        lim = cpu_limit(n)
        out[str(n)] = {**lim, "jvm_sees": proc_util.jvm_sees(lim)}
        if out[str(n)]["jvm_sees"] != n:
            log(f"--cpus {n}: a JVM started this way reports {out[str(n)]['jvm_sees']} available processors")
    return out


def cpu_line(n, f):
    if f["mechanism"] == "jvm_flag":
        return (f"- cpu{n}: -XX:ActiveProcessorCount={n} only (this OS cannot bind a process to CPUs): the JVM sees "
                f"{f['jvm_sees']} and sizes its threads for it, but runs on all {f['host_cpus']} host CPUs")
    lg = f"CPUs {_cpus(f['rest'])}" if f["rest"] else "no CPU left for it, not bound"
    flag = (f" + -XX:ActiveProcessorCount={n} (bound by affinity alone the JVM reported {f['jvm_sees_affinity_only']})"
            if f["mechanism"] == "affinity+jvm_flag" else "")
    return (f"- cpu{n}: app bound to CPUs {_cpus(f['app'])} (affinity; training too){flag}, JVM sees {f['jvm_sees']}; "
            f"load generator: {lg}; host {f['host_cpus']} CPUs")


def bound_to(cfg, manifest):
    f = manifest.get("cpus", {}).get(str(cfg["axes"].get("cpus", 0)))
    return f" (bound to CPUs {_cpus(f['app'])})" if f and f["mechanism"].startswith("affinity") else ""


def _cpus(lst):
    return ",".join(map(str, lst))


DB = None      # labdb backend for this invocation (use_db)
DB_HOW = None  # how it was chosen (fact for the manifest)


def use_db(flag=None, persist=True):
    """Lab targets with a "db" section get a database lab.py owns. A project target has none:
    the app connects with its own configuration and lab.py never touches that database."""
    global DB, DB_HOW
    if "db" not in T:
        if flag:
            die(f"--db: target {T['name']} has no database lab.py manages (the app uses its own connection)")
        DB, DB_HOW = None, None
        return None
    DB, DB_HOW = labdb.choose(T, lab_dir(), Art("jar", "plain").path, log, flag, persist)
    return DB


def check_count(n, rule):
    """'== 0', '> 0', '>= 3' ... from a profile's build checks."""
    op, num = rule.split()
    return {"==": n == int(num), ">": n > int(num), ">=": n >= int(num), "<": n < int(num),
            "<=": n <= int(num), "!=": n != int(num)}[op]


# --------------------------------------------------------------------------- configs

class Config:
    def __init__(self, mode, values):
        self.mode, self.values = mode, values
        self.props = C.MODES[mode]
        parts = [mode]
        for axis, spec in C.AXES.items():
            v = values[axis]
            if v != spec["default"]:
                parts.append(f"{spec['tag']}{v}")
        self.name = "+".join(parts)

    @property
    def variant(self):
        return self.props["jar"]


def applies(spec, props):
    return all(props.get(k) == v for k, v in spec.get("needs", {}).items())


def expand(modes, axis_args):
    configs, seen = [], set()
    for mode in modes:
        props = C.MODES[mode]
        choices = []
        for axis, spec in C.AXES.items():
            vals = axis_args.get(axis) or [spec["default"]]
            choices.append(vals if applies(spec, props) else [spec["default"]])
        for combo in itertools.product(*choices):
            cfg = Config(mode, dict(zip(C.AXES, combo)))
            if cfg.name not in seen:
                seen.add(cfg.name)
                configs.append(cfg)
    return configs


def parse_config(name):
    """'saot-trained+w300+c1' -> Config. Tokens after the mode are axis values (tag + value)."""
    mode, *tokens = name.split("+")
    if mode not in C.MODES:
        die(f"{name}: unknown mode {mode!r}; known: {', '.join(C.MODES)}")
    values = {axis: spec["default"] for axis, spec in C.AXES.items()}
    for tok in tokens:
        for axis, spec in C.AXES.items():
            if "choices" in spec and tok in spec["choices"]:
                values[axis] = tok
                break
            if spec["tag"] and tok.startswith(spec["tag"]) and tok[len(spec["tag"]):].isdigit():
                values[axis] = spec["cast"](tok[len(spec["tag"]):])
                break
        else:
            die(f"{name}: cannot read {tok!r} (axes: {', '.join(C.AXES)})")
    for axis, spec in C.AXES.items():
        if values[axis] != spec["default"] and not applies(spec, C.MODES[mode]):
            die(f"{name}: axis {axis} does not apply to mode {mode}")
    cfg = Config(mode, values)
    if cfg.name != name:
        die(f"{name}: write it in canonical order as {cfg.name!r}")
    return cfg


# --------------------------------------------------------------------------- artifacts

def source_id(allow_dirty):
    if T.get("given_jar"):  # a jar that is already built: its bytes are the source
        jar = Path(T["given_jar"])
        if not jar.is_file():
            die(f"{T['name']}: jar not found: {jar}")
        sha = hashlib.sha256(jar.read_bytes()).hexdigest()[:16]
        return {"head": f"jar:{sha}", "app_tree": sha, "dirty": False, "dirty_sha": None, "jar": str(jar)}
    root = str(troot())
    # the source fingerprint comes from git (commit, tree, uncommitted changes): the folder must be a git checkout
    git = shutil.which("git") and proc_util.run(["git", "-C", root, "rev-parse", "--is-inside-work-tree"],
                                                capture_output=True, text=True, errors="replace")
    if not git or git.returncode != 0 or git.stdout.strip() != "true":
        die(f"{T['name']}: {root} is not a git checkout" + ("" if shutil.which("git") else " (git is not on PATH)")
            + ". lab.py takes the source fingerprint from git, so it needs a git clone (a downloaded ZIP or a copied "
            "folder without .git is not one).")
    head = sh(["git", "-C", root, "rev-parse", "HEAD"]).stdout.strip()
    src = T["source"]
    watch = list(src["watch"])
    if T.get("kind") == "project":  # lab.py's own output inside the service folder is not a source change
        watch.append(f":(exclude){T['artifacts']}")
        watch.append(f":(exclude){Path(T['file']).name}")  # its content is in the recipes (build, launch, requests)
    tree = sh(["git", "-C", root, "rev-parse", f"HEAD:./{src['tree']}"]).stdout.strip()
    # -uall: every untracked file by name (plain status shows a new folder as one line, whatever is inside)
    dirty = sh(["git", "-C", root, "status", "--porcelain", "-uall", "--", *watch]).stdout.strip()
    if dirty and not allow_dirty:
        die(f"{T['name']} sources differ from the last commit (git status {' '.join(src['watch'])}):\n" + dirty +
            "\nCommit them, or pass --allow-dirty for a throwaway session.")
    diff = sh(["git", "-C", root, "diff", "HEAD", "--", *watch]).stdout if dirty else ""
    return {"head": head, "app_tree": tree, "dirty": bool(dirty),
            "dirty_sha": hashlib.sha256((dirty + diff + untracked_facts(root, watch)).encode()).hexdigest()[:12]
            if dirty else None}


def untracked_facts(root, watch):
    """git diff HEAD leaves out untracked files: path, size and mtime of each, so that editing one changes the
    fingerprint (and the jar is built again). Files in .gitignore are not listed by git: not covered."""
    names = sh(["git", "-C", root, "ls-files", "--others", "--exclude-standard", "-z", "--", *watch]).stdout
    out = []
    for name in sorted(n for n in names.split("\0") if n):
        try:
            s = (Path(root) / name).stat()
            out.append(f"{name}\t{s.st_size}\t{s.st_mtime_ns}")
        except OSError:
            out.append(f"{name}\tgone")
    return "\n".join(out)


def java_release():
    """java.specification.version of the java on PATH (e.g. "21"), as the JVM reports it."""
    p = subprocess.run(["java", "-XshowSettings:properties", "-version"], capture_output=True, text=True, errors="replace")
    m = re.search(r"^\s*java\.specification\.version = (\S+)", p.stderr, re.M)
    if not m:
        die("could not read java.specification.version from `java -XshowSettings:properties -version`")
    return m.group(1)


def java_id():
    p = subprocess.run(["java", "-version"], capture_output=True, text=True)
    return "\n".join(l for l in p.stderr.splitlines() if not l.startswith("Picked up "))


class Art:
    """One build artifact: key -> path, recipe, dependencies."""

    def __init__(self, kind, variant, train=None, cpus=0):
        self.kind, self.variant, self.train, self.cpus = kind, variant, train, cpus
        d = lab_dir() / variant
        c = f"-cpu{cpus}" if cpus else ""  # a cache trained on N CPUs is its own artifact
        self.path = {
            "jar": d / T["jar_name"],
            "ext": d / "ext" / T["jar_name"],
            "cds": d / f"app{c}.jsa",
            "aot": d / (f"aot-{train}{c}.aot" if train == "refresh" else f"aot-t{train}{c}.aot"),
            "db": lab_dir() / "db" / (DB.name if DB else "?") / "template.ok",
            "provided": Path(PROVIDED).resolve() if PROVIDED else d / "(no --cache)",
        }[kind]
        self.key = f"{kind}:{variant}" + (f":{train}" if train is not None else "") + (f":cpu{cpus}" if cpus else "")
        self.log = d / f"build-{kind}{'' if train is None else '-' + str(train)}{c}.log"

    @property
    def limit(self):
        """cpu_limit of this artifact's training (None = no limit)."""
        return cpu_limit(self.cpus)

    def app_cpus(self):
        return self.limit["app"] if self.limit else None

    def rest_cpus(self):
        return self.limit["rest"] if self.limit else None

    def cpu_flags(self):
        return self.limit["jvm_flags"] if self.limit else []

    @property
    def deps(self):
        if self.kind == "jar":
            return []
        if self.kind == "ext":
            return [Art("jar", self.variant)]
        if self.kind == "db":
            return [Art("jar", "plain")]
        return [Art("ext", self.variant)] + ([Art("db", "plain")] if "db" in T else [])

    @property
    def stamp_path(self):
        return self.path.with_name(self.path.name + ".stamp.json")

    def spring_flags(self):
        return ["-Dspring.aot.enabled=true"] if self.variant == "saot" else []


def arts_for(cfg):
    p = cfg.props
    out = ([Art("db", "plain")] if "db" in T else []) + [Art("jar", cfg.variant)]
    if p["layout"] == "ext":
        out.append(Art("ext", cfg.variant))
    if p.get("cache") == "cds":
        out.append(Art("cds", cfg.variant, cpus=cfg.values["cpus"]))
    elif p.get("cache") == "aot":
        out.append(Art("aot", cfg.variant, "refresh" if p["train"] == "refresh" else cfg.values["train"],
                       cfg.values["cpus"]))
    elif p.get("cache") == "provided":
        out.append(Art("provided", cfg.variant))
    return out


PROVIDED = None  # --cache: an AOT cache made elsewhere (mode aot-provided)
MAVEN = None  # --maven: the Maven to build with (else mvn on PATH, else the project's wrapper; see buildtool.py)
_SHA = {}


def file_sha(path):
    path = Path(path)
    if path not in _SHA:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _SHA[path] = h.hexdigest()
    return _SHA[path]


def cache_path_arg(path):
    """Path as passed to the app (which runs in the target root): relative when inside it, else absolute."""
    try:
        return str(rel(path))
    except ValueError:
        return str(Path(path).resolve())


# JVM options lab.py itself passes when it builds (trains) and verifies a cache artifact. {} = artifact path.
TRAIN_FLAGS = {"cds": ["-XX:ArchiveClassesAtExit={}"], "aot": ["-XX:AOTCacheOutput={}"]}
VERIFY_FLAGS = {"cds": ["-Xshare:on", "-XX:SharedArchiveFile={}"], "aot": ["-XX:AOTMode=on", "-XX:AOTCache={}"],
                "provided": ["-XX:AOTMode=on", "-XX:AOTCache={}"]}


def fill(flags, a, path=None):
    return [f.format(path or a.path) for f in flags]


def part_path(a):
    """Where a cache is trained: a name of this session's own, renamed to the artifact path only when complete.
    A training JVM left running by a session that was killed (kill -9 does not reach its children) still writes
    its cache when it exits, possibly much later: into its own .part file, never over a newer artifact."""
    for old in a.path.parent.glob(a.path.name + ".*.part*"):  # from earlier interrupted trainings
        try:
            old.unlink()
        except OSError:
            pass  # still open (Windows): the next build removes it
    return a.path.with_name(f"{a.path.name}.{os.getpid()}.part")


def finish_part(a, part):
    if not part.exists():
        return False
    os.replace(part, a.path)
    return True


class Builder:
    def __init__(self, src, java, dry):
        self.src, self.java, self.dry = src, java, dry
        self.mvn_extra = os.environ.get("LAB_MVN_ARGS", "").split()
        self.done = {}
        self.accepted = {}  # cache artifact -> the option of the start in which the JVM accepted it (verify_cache)
        self.planned = []  # dry run: every artifact and what would happen to it (plan.py)
        self._tool = None

    def tool_facts(self):
        """For the manifest: what the jars were (or would be) built with; nothing for a given jar."""
        return None if T.get("given_jar") else self.tool()

    def uses_maven(self):
        return any("{mvnw}" in x for v in T["build"]["variants"].values() for x in v.get("cmd", []))

    def tool(self):
        """buildtool.facts for this target (asked once per invocation): the Maven lab.py builds with (if the build
        command uses {mvnw}) and the JDK it builds with (JAVA_HOME = java.home of the java on PATH)."""
        if self._tool is None:
            if self.uses_maven():
                self._tool = buildtool.facts(MAVEN, troot() / T["build"]["cwd"])
            else:
                self._tool = {"build_java_home": buildtool.java_home(), "java_home_env": os.environ.get("JAVA_HOME")}
        return self._tool

    def recipe(self, a):
        r = {"kind": a.kind, "variant": a.variant, "train": a.train, "java": self.java,
             "deps": [self.stamp(d) for d in a.deps]}
        if a.kind == "jar":
            # only the assets/bench-app/ tree matters for the jar, not the commit (script-only commits keep jars fresh)
            r.update(src={k: self.src[k] for k in ("app_tree", "dirty_sha")}, mvn_extra=self.mvn_extra)
            if "given" not in T["build"]["variants"][a.variant] and self.uses_maven():
                m = self.tool()["maven"]  # another Maven version may build another jar
                r.update(maven=m.get("version") or "unknown")
            if T.get("kind") == "project":
                r.update(build=T["build"]["variants"][a.variant])
        if a.kind == "aot" and a.train != "refresh":
            r.update(train_rate=C.TRAIN_RATE)
            if T.get("requests"):  # the training load is part of what the cache holds
                r.update(requests=hashlib.sha256(targetfile.requests_tsv(T["requests"]).encode()).hexdigest()[:16])
        if a.kind in ("cds", "aot") and a.cpus:  # trained on N CPUs: how (affinity or JVM flag only) is part of it
            r.update(cpus={k: a.limit[k] for k in ("n", "mechanism", "jvm_flags")})
        if a.kind in ("cds", "aot") and T.get("launch"):
            r.update(launch=T["launch"])  # the developer's own options: training and runs use the same
        if a.kind == "db":
            r.update(template=T["db"]["template"], **DB.recipe())
        if a.kind == "provided":  # not built here: the file's bytes are what the runs use
            r.update(sha256=file_sha(a.path) if a.path.is_file() else None)
        return r

    def stamp(self, a):
        return hashlib.sha256(json.dumps(self.recipe(a), sort_keys=True).encode()).hexdigest()[:16]

    def status(self, a):
        if a.kind == "provided":
            return "provided" if a.path.is_file() else "missing"
        if not a.path.exists() or not a.stamp_path.exists():
            return "missing"
        try:
            ok = json.loads(a.stamp_path.read_text(encoding="utf-8")).get("stamp") == self.stamp(a)
        except (OSError, ValueError):
            ok = False
        if not ok:
            return "stale"
        if a.kind == "db" and not DB.exists(T["db"]["template"]):
            return "missing (not in the container)"
        return "fresh" if all(self.status(d) == "fresh" for d in a.deps) else "stale"

    def ensure(self, a):
        if a.key in self.done:
            return
        for d in a.deps:
            self.ensure(d)
        if a.kind == "db" and not self.dry:
            try:
                DB.ensure()  # after the jar: the driver (and H2 itself) comes from the app jar
            except RuntimeError as e:
                die(str(e))
        if a.kind == "provided":
            self.ensure_provided(a)
            self.done[a.key] = True
            return
        status = self.status(a)
        if self.dry:
            self.planned.append(self.planned_step(a, status))
        elif status != "fresh":
            self.build(a, status)
        if a.kind in ("cds", "aot") and not self.dry:
            rejected = self.verify_cache(a, reused=status == "fresh")
            if rejected is not None:
                # a cache built earlier and reused: the JVM decides whether it fits (e.g. the skill folder was
                # copied without keeping file times, which the cache records for every jar); build it again once
                log(f"  {a.key}: the JVM rejects the existing cache; building it again. The JVM's reason:\n"
                    + "\n".join("    " + l for l in rejected))
                self.build(a, "rejected by the JVM")
                self.verify_cache(a)
        self.done[a.key] = True

    def planned_step(self, a, status):
        try:  # the stamp of an earlier build tells how long the step took then, also when it must be done again
            old = json.loads(a.stamp_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        return {"key": a.key, "kind": a.kind, "variant": a.variant, "train": a.train, "cpus": a.cpus,
                "status": status,
                "path": str(rel(a.path)), "last_s": old.get("build_s"), "last": old.get("built")}

    def build(self, a, status):
        log(f"building {a.key} ({status})")
        # the stamp says "this artifact is complete": gone while the build runs, so a build that is
        # interrupted (crash, kill -9, power loss) leaves no stamp and the next session builds again
        a.stamp_path.unlink(missing_ok=True)
        t = time.monotonic()
        getattr(self, "build_" + a.kind)(a)
        a.stamp_path.write_text(json.dumps({"stamp": self.stamp(a), "recipe": self.recipe(a),
                                             "built": dt.datetime.now().isoformat(timespec="seconds"),
                                             "build_s": round(time.monotonic() - t, 1),
                                             **({"train_stop": a.train_stop} if getattr(a, "train_stop", None) else {}),
                                             **({"train_load": a.train_load} if getattr(a, "train_load", None) else {}),
                                             # the training command as run (not part of the recipe: no stamp
                                             # changes); doctor --cache --train-cmd compares it with a run
                                             **({"train_cmd": a.train_cmd} if getattr(a, "train_cmd", None) else {})},
                                            indent=2), encoding="utf-8")

    def ensure_provided(self, a):
        """A cache made elsewhere: nothing is built. The JVM is asked first whether the run command can use it
        (doctor --cache); if not, the session stops with the JVM's own reasons (a default run would silently
        start without the cache and measure that). Then the same AOTMode=on start as for lab's own caches."""
        if not PROVIDED:
            die(f"mode aot-provided needs --cache <AOT cache file>")
        if not a.path.is_file():
            die(f"--cache {PROVIDED}: file not found")
        if self.dry:
            log(f"provided cache {a.path} (sha256 {file_sha(a.path)[:16]}): would be checked before the runs")
            return
        cfg_cmd = getattr(a, "run_cmd", None)
        facts = cachecheck.cache_facts(a.path, None, argv=cfg_cmd, cwd=troot(), env=app_env(new_ports(), "run_db"),
                                       expand=targetfile.expand_all)
        self.provided_check = facts
        c = facts["check"]
        if c.get("verdict") != "valid":
            die(f"provided cache {a.path}: the JVM's answer for the run command is {c.get('verdict', c.get('unknown'))}:\n"
                + "\n".join("  " + r for r in c.get("reasons", [])[:12]))
        log(f"  provided cache {a.path.name}: JVM verdict valid ({len(c['checked'])} classpath entries ok)")
        self.verify_cache(a)
        facts["aotmode_on"] = "accepted"  # verify_cache stops the session otherwise

    # -- recipes
    def build_jar(self, a):
        b = T["build"]
        v = b["variants"][a.variant]
        a.path.parent.mkdir(parents=True, exist_ok=True)
        if "given" in v:  # lab-target.json "jar": copied as is (mtime kept)
            shutil.copy2(v["given"], a.path)
            return
        for d in b["clean"]:
            shutil.rmtree(troot() / d, ignore_errors=True)
        cwd = troot() / b["cwd"]
        tool = self.tool()
        home = tool["build_java_home"]
        if not home:
            raise RuntimeError("could not read java.home of the java on PATH (java -XshowSettings:properties -version)")
        log(f"  {a.key}: build JDK = java on PATH (JAVA_HOME={home}"
            + (")" if tool["java_home_env"] in (None, home) else f"; JAVA_HOME of this shell was {tool['java_home_env']})"))
        # absolute paths: on Windows the program is not looked up in cwd= (only in PATH and our own cwd)
        wrappers = {"{gradlew}": str(cwd / ("gradlew.bat" if os.name == "nt" else "gradlew"))}
        if self.uses_maven():
            m = tool["maven"]
            if "error" in m:
                raise RuntimeError(f"{a.key}: {m['error']}")
            wrappers["{mvnw}"] = m["path"]
            log(f"  {a.key}: Maven {m['version']} ({m['how']}: {m['path']})")
        cmd = []
        for x in v["cmd"]:
            if x == "{extra}":
                cmd += self.mvn_extra
                continue
            for k, w in wrappers.items():
                x = x.replace(k, w)
            if "{java_release}" in x:
                x = x.replace("{java_release}", java_release())
                log(f"  {a.key}: compiled for Java {java_release()} (java on PATH)")
            cmd.append(x)
        sh(cmd, cwd=cwd, env=buildtool.build_env(home))
        out = b.get("output") or v["output"]
        found = sorted(f for f in troot().glob(out) if not f.name.endswith(("-plain.jar", "-sources.jar", "-javadoc.jar")))
        if len(found) != 1:
            raise RuntimeError(f"{a.key}: build output {out!r} matched {[str(rel(f)) for f in found]}, expected one jar")
        shutil.copy2(found[0], a.path)
        names = zipfile.ZipFile(a.path).namelist()
        for needle, rule in b["checks"].get(a.variant, {}).items():
            n = sum(needle in x for x in names)
            if not check_count(n, rule):
                raise RuntimeError(f"{a.key}: unexpected count of {needle} in jar: {n}")
            log(f"  {a.key}: {needle} = {n} (ok)")

    def build_db(self, a):
        t = T["db"]["template"]
        DB.create_empty(t)
        ports = new_ports()
        a.path.parent.mkdir(parents=True, exist_ok=True)
        with open(a.log, "w", encoding="utf-8") as f:
            p = subprocess.run(app_cmd(["-Dspring.context.exit=onRefresh"], Art("jar", "plain").path,
                                       T["db"]["seed_args"], ports),
                               stdout=f, stderr=subprocess.STDOUT, env=app_env(ports, "template"), cwd=troot())
        if p.returncode != 0:
            raise RuntimeError(f"{a.key}: seeding failed, see {a.log}")
        DB.analyze(t)
        counts = DB.sql(T["db"]["summary_sql"], db=t)
        a.path.write_text(counts + "\n", encoding="utf-8")
        log(f"  {a.key}: {counts}")

    def build_ext(self, a):
        shutil.rmtree(a.path.parent, ignore_errors=True)
        sh(["java", "-Djarmode=tools", "-jar", str(Art("jar", a.variant).path), "extract",
            "--destination", str(a.path.parent)])

    def _exit_on_refresh(self, flags, a, part):
        reset_db("run_db")
        ports = new_ports()
        a.train_cmd = app_cmd([*a.cpu_flags(), *flags, *a.spring_flags(), "-Dspring.context.exit=onRefresh"],
                              Art("ext", a.variant).path, [], ports)
        with open(a.log, "w", encoding="utf-8") as f:
            p = proc_util.run(targetfile.expand_all(a.train_cmd), a.app_cpus(),
                              stdout=f, stderr=subprocess.STDOUT, env=app_env(ports, "run_db"), cwd=troot())
        remove_options_line(a.log)
        if p.returncode != 0 or not finish_part(a, part):
            raise RuntimeError(f"{a.key}: training failed, see {a.log}")

    def build_cds(self, a):
        a.path.unlink(missing_ok=True)
        part = part_path(a)
        self._exit_on_refresh(fill(TRAIN_FLAGS["cds"], a, part), a, part)

    def build_aot(self, a):
        a.path.unlink(missing_ok=True)
        part = part_path(a)
        if a.train == "refresh":
            return self._exit_on_refresh(fill(TRAIN_FLAGS["aot"], a, part), a, part)
        bench.compile_loadgen()
        ports = new_ports()
        reset_db("run_db")
        a.train_cmd = app_cmd([*a.cpu_flags(), *a.spring_flags(), *fill(TRAIN_FLAGS["aot"], a, part)],
                              Art("ext", a.variant).path, [], ports)
        with open(a.log, "w", encoding="utf-8") as f:
            proc = proc_util.popen(targetfile.expand_all(a.train_cmd), a.app_cpus(),
                                   stdout=f, stderr=subprocess.STDOUT, env=app_env(ports, "run_db"), cwd=troot(),
                                   **proc_util.spawn_kwargs())
        train_csv = a.path.with_suffix(".train.csv")  # the training load, per second (a record, never read back)
        csv_part = part_path(SimpleNamespace(path=train_csv))  # same reason as the cache: a load generator left by
        try:                                                    # a killed session keeps writing to its own file
            wait_ready(proc, ports, a.log)
            a.train_load = run_load(ports, "--duration-s", a.train, "--rate", C.TRAIN_RATE, "--out", csv_part,
                                    cpus=a.rest_cpus())
            os.replace(csv_part, train_csv)
            if a.train_load["errors"]:
                log(f"  {a.key}: training load: failed {bench.failed_text(a.train_load)}")
        finally:
            # the JVM writes the cache on its exit path: SIGTERM (Linux/macOS), Ctrl+C (Windows); see proc.py
            a.train_stop = proc_util.stop(proc, grace_s=300, before_kill=lambda q: thread_dump(q, a.log))
            remove_options_line(a.log)
        if not finish_part(a, part):
            raise RuntimeError(f"{a.key}: no cache written (training stopped by: {a.train_stop}), see {a.log}\n"
                               + tail(a.log, 15))

    def verify_cache(self, a, reused=False):
        """A start with the cache required (AOTMode=on / -Xshare:on). Not accepted: the session stops with the JVM's
        last lines, except for a cache lab.py built earlier and reuses (reused=True): then those lines are returned
        and the caller builds it again. Accepted: None."""
        flag = fill(VERIFY_FLAGS[a.kind], a)
        ports = new_ports()
        cmd = app_cmd([*a.cpu_flags(), *flag, *a.spring_flags(), "-Dspring.context.exit=onRefresh"],
                      Art("ext", a.variant).path, [], ports)
        p = proc_util.run(targetfile.expand_all(cmd), a.app_cpus(),
                          capture_output=True, text=True, errors="replace", env=app_env(ports, "run_db"), cwd=troot())
        if p.returncode != 0:
            why = [l for l in (p.stdout + "\n" + p.stderr).splitlines() if l.strip() and not l.startswith("Picked up ")]
            reasons = [l for l in why if re.search(r"\[(aot|cds)|AOT|CDS|shared", l)] or why or [f"exit {p.returncode}"]
            if reused:
                return reasons[-8:]
            die(f"{a.key} is not accepted by the JVM (exit {p.returncode}):\n" + "\n".join(reasons[-8:]))
        log(f"  {a.key}: accepted by the JVM ({a.path.stat().st_size / 1e6:.1f} MB)")
        self.accepted[a.key] = VERIFY_FLAGS[a.kind][0]
        return None


def run_load(ports, *args, cpus=None):
    """The load generator against the application on ports, with the target's requests; returns its result."""
    p = sh(["java", "-cp", str(bench.LOADGEN_OUT), "LoadGen", "--url", base_url(ports), *map(str, args), *load_args()],
           cpus=cpus)
    return bench.load_result(p.stdout)


def remove_options_line(path):
    """The JVM that assembles an AOT cache gets the options of the training JVM in JAVA_TOOL_OPTIONS and prints them,
    with the values of ${NAME} in them. The training log keeps the line without the options."""
    path = Path(path)
    head = b"Picked up JAVA_TOOL_OPTIONS:"
    text = path.read_bytes()
    if head in text:
        path.write_bytes(re.sub(re.escape(head) + rb"[^\r\n]*", head + b" (removed by lab.py)", text))


def tail(path, n):
    try:
        return "\n".join(Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def thread_dump(proc, log_path):
    """Before a training JVM is killed: its threads (jcmd Thread.print), so the hang is a recorded fact."""
    out = Path(log_path).with_suffix(".threads.txt")
    p = subprocess.run(["jcmd", str(proc.pid), "Thread.print"], capture_output=True, text=True, errors="replace",
                       timeout=60)
    out.write_text(p.stdout + p.stderr, encoding="utf-8")
    log(f"  training JVM did not exit: thread dump in {rel(out)}")


def wait_ready(proc, ports, log_path, timeout=120):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"process exited ({proc.returncode}) before ready, see {log_path}")
        if bench.http_get(ready_url(ports))[0] == 200:
            return
        time.sleep(0.1)
    raise RuntimeError(f"not ready within {timeout}s, see {log_path}")


# --------------------------------------------------------------------------- database (see labdb.py)

def reset_db(role):
    """role = "run_db" | "warm_db" | "template" (names from the profile). No-op without a lab database."""
    if DB:
        DB.reset(T["db"][role])


def db_env(role):
    return DB.env(T["db"][role]) if DB and role else {}


# --------------------------------------------------------------------------- starting the target app
# Every start (seeding, cache training and verification, warm instance, measured runs) goes through
# app_cmd/app_env, so the developer's own options (lab-target.json "launch") are the same everywhere:
# an AOT cache requires the same JVM options (e.g. --add-opens) in training and in production.

def new_ports():
    p = {"port": bench.free_port()}
    if T.get("management_port_arg"):
        p["mgmt_port"] = bench.free_port()
    return p


def sub_ports(text, ports):
    for k, v in (ports or {}).items():
        text = text.replace("{" + k + "}", str(v))
    return text


def app_cmd(jvm, jar, app=(), ports=None):
    """java <developer jvm options> <lab.py jvm options> -jar <jar> <developer args> <lab.py args> <port args>.
    ports=None keeps {port}/{mgmt_port} placeholders (bench.one_run fills them)."""
    L = T.get("launch", {})
    port_args = [x for x in (T.get("port_arg"), T.get("management_port_arg")) if x]
    argv = ["java", *L.get("jvm_opts", []), *jvm, "-jar", str(jar), *L.get("args", []), *app, *port_args]
    return [sub_ports(x, ports) for x in argv] if ports else argv


def app_env(ports, db_role=None):
    env = dict(os.environ, **{k: targetfile.expand(sub_ports(v, ports)) for k, v in T.get("launch", {}).get("env", {}).items()})
    if T.get("port_env"):
        env[T["port_env"]] = str(ports["port"])
    env.update(db_env(db_role))
    return env


def base_url(ports):
    return f"http://127.0.0.1:{ports['port']}"


def ready_url(ports):
    r = T["ready_path"]
    return sub_ports(r, ports) if r.startswith("http") else base_url(ports) + r


def load_facts():
    """What a load of this target consists of (manifest and plan)."""
    if T.get("requests") or T.get("kind") == "project":
        return targetfile.load_facts(T["requests"])
    return {"source": "bench-loadgen (built-in mix)"}


def missing_requests(configs, duration_s):
    """Why this session needs the target's requests although it has none; None if it does not."""
    if T.get("kind") != "project" or T["requests"]:
        return None
    trained = sorted({c.mode for c in configs if c.props.get("train") == "load"})
    needs = (["--duration-s above 0 puts load on the application"] if duration_s > 0 else []) + (
        [f"the cache of {', '.join(trained)} is trained with load"] if trained else [])
    return f"{Path(T['file']).name} has no 'requests', but {' and '.join(needs)}" if needs else None


def need_requests(configs, duration_s):
    if why := missing_requests(configs, duration_s):
        die(why)


def requests_file():
    """The target's request list in LoadGen's format (written next to the artifacts)."""
    f = lab_dir() / "requests.tsv"
    text = targetfile.requests_tsv(T["requests"])
    if not f.exists() or f.read_text(encoding="utf-8") != text:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return f


def load_args():
    """LoadGen arguments: the target's own requests, or none (bench-app's built-in mix, which only bench-app gets)."""
    if T.get("requests"):
        return ["--requests", str(requests_file())]
    if T.get("kind") == "project":
        raise RuntimeError(f"{Path(T['file']).name} has no 'requests', so there is no load to send")
    return []


def axis_app_args(axis, spec, value):
    """App arguments for an axis that needs the app's cooperation (spec target_arg), from the target profile."""
    if "target_arg" not in spec or value == spec["default"]:
        return []
    args = T.get("axis_args", {}).get(spec["target_arg"])
    if args is None:
        die(f"--{axis} {value}: target {T['name']} has no axis_args[{spec['target_arg']!r}] in its profile, "
            f"so this axis cannot be used with it")
    return [x.format(value=value) for x in args]


def launch_cmd(cfg):
    jvm, app = [], []
    for axis, spec in C.AXES.items():
        if applies(spec, cfg.props):
            jvm += spec.get("jvm", lambda v: [])(cfg.values[axis])
            app += axis_app_args(axis, spec, cfg.values[axis])
    jvm += cpu_flags(cfg.values["cpus"])
    if cfg.props.get("spring_aot"):
        jvm.append("-Dspring.aot.enabled=true")
    arts = arts_for(cfg)
    cache = arts[-1] if arts[-1].kind in ("cds", "aot", "provided") else None
    if cache:
        jvm.append(("-XX:SharedArchiveFile=" if cache.kind == "cds" else "-XX:AOTCache=") + cache_path_arg(cache.path))
    jar = [a for a in arts if a.kind in ("jar", "ext")][-1]
    return app_cmd(jvm, rel(jar.path), app)


# --------------------------------------------------------------------------- what the JVM on PATH supports

def jvm_options_of(cfg):
    """Every JVM option a config uses: its launch command plus what building/verifying its artifacts passes."""
    opts = list(launch_cmd(cfg))
    for a in arts_for(cfg):
        opts += fill(TRAIN_FLAGS.get(a.kind, []) + VERIFY_FLAGS.get(a.kind, []), a)
    return opts


def supported_configs(configs, skip_unsupported):
    """Ask the JVM on PATH which -XX flags it recognizes (doctor.jvm_flags) and keep the configs it can run.

    No table of "feature X since JDK N": the JVM's own answer is the fact, for any vendor and any future release."""
    known = doctor.jvm_flags("java")
    if known is None:
        die("cannot ask the JVM on PATH for its flags: java " + " ".join(doctor.FLAGS_PROBE))
    missing = {}
    for c in configs:
        names = sorted(set(n for n in doctor.xx_names(jvm_options_of(c)) if n not in known))
        if names:
            missing[c.name] = names
    if not missing:
        return configs, {}
    java = java_id().splitlines()[0] if java_id() else "java on PATH"
    lines = "\n".join(f"  {name}: -XX:{', -XX:'.join(n)}" for name, n in missing.items())
    if not skip_unsupported:
        die(f"{java} does not recognize options these configs use:\n{lines}\n"
            f"(--skip-unsupported leaves them out and runs the rest; python3 scripts/lab.py doctor --env shows this JVM)")
    kept = [c for c in configs if c.name not in missing]
    log(f"{java} does not recognize options of {len(missing)} config(s), left out (--skip-unsupported):\n{lines}")
    if not kept:
        die("no config left to run with this JVM")
    return kept, missing


# --------------------------------------------------------------------------- environment checks

def power_source():
    return proc_util.power_source()


def host_info():
    info = {"os": platform.platform(), "machine": platform.machine(), "cpus": os.cpu_count(),
            "python": platform.python_version(), "memory_metric": proc_util.memory_metric()}
    if platform.system() == "Darwin":
        for k in ("machdep.cpu.brand_string", "hw.memsize", "hw.perflevel0.physicalcpu", "hw.perflevel1.physicalcpu"):
            p = subprocess.run(["sysctl", "-n", k], capture_output=True, text=True)
            if p.returncode == 0:
                info[k] = p.stdout.strip()
    return info


# --------------------------------------------------------------------------- metrics + report

def settle(p50, rule):
    """Seconds until warm. rule = C.SETTLE (relative, see lab_config) or {"p50_ms": X} (old fixed rule)."""
    if "p50_ms" in rule:
        return next((i for i in range(len(p50)) if all(v <= rule["p50_ms"] for v in p50[i:i + 3])), len(p50))
    steady = st.median(p50[min(rule["steady_from_s"], len(p50) // 2):])
    win = min(rule["window_s"], len(p50))
    thr = steady * (1 + rule["tolerance"])
    return next((i for i in range(len(p50) - win + 1) if st.mean(p50[i:i + win]) <= thr), len(p50))


def settle_rule(settings):
    """The rule a session was measured with (older sessions recorded a fixed p50 threshold, settle_p50_ms)."""
    return settings["settle"] if "settle" in settings else {"p50_ms": settings["settle_p50_ms"]}


def settle_text(rule):
    if "p50_ms" in rule:
        return f"first second where p50 stays <= {rule['p50_ms']} ms for 3 s"
    return (f"start of the first {rule['window_s']} s window whose mean p50 is within {rule['tolerance']:.0%} "
            f"of the run's steady p50 (median from s{rule['steady_from_s']} to the end)")


def run_metrics(run_dir, rule=None):
    """The report's metrics of one run. A startup-only run (--duration-s 0) has no "load" in run.json and no
    warmup.csv: its load metrics are None (shown as "–")."""
    r = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    m = {
        "ready_ms": r.get("ready_ms"),
        "cold_req_ms": r.get("first_latency_ms"),
        "rss_ready_mb": r.get("rss_ready_mb"),
        "rss_peak_mb": r.get("rss_peak_mb"),
        **dict.fromkeys(("s0_p99", "s0_max", "p99_s1_5", "settle_s", "load_p99", "errors", "warmup_ms")),
    }
    if "load" in r:
        with open(run_dir / "warmup.csv", encoding="utf-8") as f:
            w = list(csv.DictReader(f))
        s1_5 = [float(x["p99_ms"]) for x in w[1:6]]
        m.update(s0_p99=float(w[0]["p99_ms"]), s0_max=float(w[0]["max_ms"]),
                 p99_s1_5=st.median(s1_5) if s1_5 else None,
                 settle_s=settle([float(x["p50_ms"]) for x in w], rule or C.SETTLE),
                 load_p99=r["load"]["p99_ms"], errors=r["load"]["errors"])
    log_text = (run_dir / "app.log").read_text(encoding="utf-8", errors="replace")
    if T.get("warmup_log_re") and (mm := re.search(T["warmup_log_re"], log_text)):
        m["warmup_ms"] = int(mm.group(4))
        m["errors"] = (m["errors"] or 0) + int(mm.group(3))
    return m


def read_metrics(run_dir):
    """run_metrics of a run that was just measured. If they cannot be read, the application did nothing wrong:
    lab.py or the files are broken, and every later run would end the same way. So the session stops here; the
    raw data stays, and the run counts as measured (lab.py report reads it once the cause is fixed)."""
    try:
        return run_metrics(run_dir)
    except Exception as e:
        die(f"{rel(run_dir)} was measured, but its results cannot be read: {type(e).__name__}: {e}\n"
            "The application is not the cause. The raw data is kept; no further run was started.")


def nothing_works(rounds, configs, failures):
    """Stop early? One failed start can be chance, so every config gets a second try first."""
    return rounds >= 2 and failures == rounds * configs


def run_line(m):
    """One finished run in the log: the load metrics only if there was a load."""
    parts = [f"ready {m['ready_ms']:.0f} ms", f"cold req {m['cold_req_ms']:.1f} ms"]
    if m["load_p99"] is not None:
        parts += [f"s0 p99 {m['s0_p99']:.1f} ms", f"settle {m['settle_s']} s"]
    parts.append(f"RSS {m['rss_ready_mb']:.0f} MB")
    if m["errors"] is not None:
        parts.append(f"errors {m['errors']}")
    return ", ".join(parts)


def estimate_text(runs, duration_s):
    """lab.py's own time estimate for the runs of a session (builds and cache training come on top)."""
    s = runs * (duration_s + C.RUN_OVERHEAD_S if duration_s > 0 else C.STARTUP_RUN_S)
    return f"~{s / 60:.0f} min" if s >= 90 else "~1 min"


def collect(session, rule):
    rows = []
    for meta in sorted(session.glob("*/run-*/lab.json")):
        info = json.loads(meta.read_text(encoding="utf-8"))
        if info.get("status") != "ok":
            continue
        rows.append({**info, **run_metrics(meta.parent, rule)})
    return rows


def medians(rows):
    by = {}
    for r in rows:
        by.setdefault(r["config"], []).append(r)
    out = {}
    for name, rs in by.items():
        out[name] = {"n": len(rs)}
        for key, _, _ in C.METRICS:
            vals = [r[key] for r in rs if r.get(key) is not None]
            if vals:
                out[name][key] = (st.median(vals), min(vals), max(vals))
    return out


def evaluate(expect, med):
    m = EXPECT_RE.match(expect)
    if not m:
        return f"| `{expect}` | – | – | INVALID (use: A vs B: metric <= -30%) |"
    a, b, metric, op, num, pct = m.groups()
    if a not in med or b not in med or metric not in med[a] or metric not in med[b]:
        return f"| `{expect}` | – | – | NO DATA |"
    va, vb = med[a][metric][0], med[b][metric][0]
    delta = (va - vb) / vb * 100 if pct else va - vb
    ok = {"<=": delta <= float(num), ">=": delta >= float(num), "<": delta < float(num), ">": delta > float(num)}[op]
    return f"| `{expect}` | {vb:.4g} → {va:.4g} | {delta:+.1f}{pct} | **{'PASS' if ok else 'FAIL'}** |"


def _size_mb(path):
    p = Path(path)
    if p.is_file():
        return round(p.stat().st_size / 1e6, 1)
    if p.is_dir():
        return round(sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) / 1e6, 1)
    return None


def art_cost(a, since):
    """What an artifact cost, from its stamp (written when it was built; no new measurement):
    build_s = jar build, extract, or cache training (JVM start + load + exit, as timed then), size_mb,
    built (when) and built_this_session (built at or after `since`, this session's start)."""
    if a.kind == "provided":
        ff = cachecheck.file_facts(a.path)
        return {"kind": "provided", "path": str(a.path), "size_mb": _size_mb(a.path), "mtime": ff.get("mtime"),
                "sha256": file_sha(a.path) if a.path.is_file() else None, "built_this_session": False}
    try:
        st_ = json.loads(a.stamp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"kind": a.kind, "recorded": False}
    out = {"kind": a.kind, "build_s": st_.get("build_s"), "built": st_.get("built"),
           "built_this_session": bool(st_.get("built")) and st_["built"] >= since}
    if st_.get("train_load"):
        out["train_load"] = st_["train_load"]
    if a.kind != "db":
        out["size_mb"] = _size_mb(a.path.parent if a.kind == "ext" else a.path)
    return out


def config_cost(cfg, since, accepted):
    """accepted = Builder.accepted: a cache the JVM accepted before the runs gets "jvm_check"."""
    return {a.key: {**art_cost(a, since),
                    **({"jvm_check": {"accepted": True, "option": accepted[a.key]}} if a.key in accepted else {})}
            for a in arts_for(cfg)}


def cost_cells(c):
    """(cache MB, train s, build+extract s, built in this session) of a manifest config, None if not recorded."""
    cost = c.get("cost")
    if not cost:
        return None
    cache = [v for v in cost.values() if v.get("kind") in ("aot", "cds", "provided")]
    build = [v for v in cost.values() if v.get("kind") in ("jar", "ext") and v.get("build_s") is not None]
    now = [v["kind"] for v in cost.values() if v.get("built_this_session")]
    label = ", ".join(now) if now else "no (reused)"
    if cache and cache[0]["kind"] == "provided":
        label = "cache provided (not built here)" + (f"; built now: {', '.join(now)}" if now else "")
    return (cache[0].get("size_mb") if cache else None,
            cache[0].get("build_s") if cache else None,
            round(sum(v["build_s"] for v in build), 1) if build else None,
            label)


def cost_table(manifest):
    L = ["", "## Cost", "",
         "From the artifacts' stamps: train s = cache training as timed when it was built (JVM start, training load, "
         "exit); build+extract s = jar build + extract layout.", "",
         "| config | cache MB | train s | build+extract s | built in this session |", "|---|---:|---:|---:|---|"]
    fmt = lambda v: "–" if v is None else f"{v:g}"
    for c in manifest["configs"]:
        cells = cost_cells(c)
        L.append(f"| {c['name']} | " + (" | ".join(map(fmt, cells[:3])) + f" | {cells[3]} |" if cells
                                         else "(not recorded) | | | |"))
    return L


CURVE_COLUMNS = ["config", "second", "p50_ms", "p99_ms", "rss_mb", "runs"]


def run_curve(run_dir):
    """{second: (p50, p99, rss)} of one run. second = whole seconds since the load started: warmup.csv buckets
    as they are; rss.csv samples (ms since launch) shifted by run.json load_start_ms, median per second."""
    curve = {}
    if not (run_dir / "warmup.csv").exists():  # startup only (--duration-s 0)
        return curve
    with open(run_dir / "warmup.csv", encoding="utf-8") as f:
        for x in csv.DictReader(f):
            curve[int(float(x["bucket_start_s"]))] = [float(x["p50_ms"]), float(x["p99_ms"]), None]
    load_start = json.loads((run_dir / "run.json").read_text(encoding="utf-8")).get("load_start_ms")
    rss_file = run_dir / "rss.csv"
    if load_start is not None and rss_file.exists():
        by = {}
        with open(rss_file, encoding="utf-8") as f:
            for x in csv.DictReader(f):
                by.setdefault(int((float(x["t_ms"]) - load_start) // 1000), []).append(float(x["rss_mb"]))
        for sec, vals in by.items():
            if sec in curve:
                curve[sec][2] = st.median(vals)
    return curve


def write_curves(session, order):
    """curves.csv: per config and second since the load started, the median across the session's ok runs of
    p50, p99 (from each run's warmup.csv) and memory (rss.csv; the metric named in run.json memory_metric).
    runs = how many runs have that second."""
    per = {}
    for meta in sorted(session.glob("*/run-*/lab.json")):
        info = json.loads(meta.read_text(encoding="utf-8"))
        if info.get("status") == "ok":
            per.setdefault(info["config"], []).append(run_curve(meta.parent))
    rows = []
    for name in [n for n in order if n in per] + sorted(set(per) - set(order)):
        curves = per[name]
        for sec in sorted({s for c in curves for s in c}):
            pts = [c[sec] for c in curves if sec in c]
            rss = [p[2] for p in pts if p[2] is not None]
            rows.append([name, sec, round(st.median(p[0] for p in pts), 3), round(st.median(p[1] for p in pts), 3),
                         round(st.median(rss), 1) if rss else "", len(pts)])
    with open(session / "curves.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(CURVE_COLUMNS)
        w.writerows(rows)
    return session / "curves.csv"


def warnings(manifest, rows):
    battery = [r for r in rows if r.get("power") not in ("AC", "n/a")]
    failures = manifest.get("failures") or []
    return ([f"> WARNING: {len(battery)} run(s) not on AC power."] if battery else []) + (
        [f"> WARNING: {len(failures)} failed run(s): " + "; ".join(failures)] if failures else [])


def write_report(session, post_hoc=()):
    manifest = json.loads((session / "manifest.json").read_text(encoding="utf-8"))
    rule = settle_rule(manifest["settings"])
    rows = collect(session, rule)
    med = medians(rows)
    order = [c["name"] for c in manifest["configs"]]
    loaded = manifest["settings"]["duration_s"] > 0
    L = [f"# {session.name}", "",
         f"- started {manifest['started']}, finished {manifest.get('finished', '–')}",
         f"- commit {manifest['source']['head'][:10]}{' (DIRTY)' if manifest['source']['dirty'] else ''}, "
         f"JDK: {next((l for l in manifest['java'].splitlines() if not l.startswith('Picked up')), '?')}",
         f"- host: {manifest['host'].get('machdep.cpu.brand_string', manifest['host']['machine'])}, {manifest['host']['cpus']} cpus",
         (f"- load: {manifest['settings']['duration_s']} s at {manifest['settings']['rate']} req/s, "
          f"warm client: {'yes' if manifest['settings']['warm_client'] else 'no'}, " if loaded else
          "- load: none (--duration-s 0: startup and the first request only; no load metrics), ")
         + f"runs per config: {manifest['runs']}, rotating order",
         *([f"- settle = {settle_text(rule)}"] if loaded else []),
         (f"- cold req = first GET {manifest['settings']['probe_path']} once readiness is 200"
          if manifest["settings"].get("probe_after_ready") else
          "- cold req = first GET /api/products/1 from port open, NOT gated on readiness "
          "(with +w300 it races the self-warmup: not comparable)"),
         db_line(manifest.get("db")),
         *target_lines(manifest),
         *provided_lines(manifest),
         *[cpu_line(n, f) for n, f in manifest.get("cpus", {}).items()],
         *unsupported_lines(manifest),
         ""]
    head = ["| hypothesis | baseline → candidate (medians) | change | result |", "|---|---|---|---|"]
    exps = [(e, "pre-registered") for e in manifest.get("expect", [])] + [(e, "post-hoc") for e in post_hoc]
    results = [evaluate(e, med)[:-2] + f" ({kind}) |" for e, kind in exps]
    block = summary.lines(session, manifest, med, C.MODES, warnings(manifest, rows), head + results if exps else ())
    L[2:2] = [*block, "", "## Session", ""]
    L += ["## Hypotheses", "", *head] + (results or ["| (none) | | | |"])
    L += ["", "## Medians (min–max)", "",
          "| config | n | " + " | ".join(lbl for _, lbl, _ in C.METRICS) + " |",
          "|---|---:|" + "---:|" * len(C.METRICS)]
    for name in order:
        if name not in med:
            L.append(f"| {name} | 0 |" + " – |" * len(C.METRICS))
            continue
        cells = []
        for key, _, fmt in C.METRICS:
            if key not in med[name]:
                cells.append("–")
                continue
            v, lo, hi = med[name][key]
            cells.append(fmt.format(v) if lo == hi else f"{fmt.format(v)} ({fmt.format(lo)}–{fmt.format(hi)})")
        L.append(f"| {name} | {med[name]['n']} | " + " | ".join(cells) + " |")
    L += cost_table(manifest)
    L += ["", "## Commands", ""] + [f"- **{c['name']}**: `{' '.join(c['cmd'])}`" + bound_to(c, manifest)
                                    for c in manifest["configs"]]
    L += ["", "Per-run values: runs.csv. "
          + ("Per-second medians (p50, p99, memory since the load started): curves.csv. "
             "Raw data: <config>/run-N/ (app.log, warmup.csv, rss.csv, run.json)." if loaded else
             "Raw data: <config>/run-N/ (app.log, rss.csv, run.json).")]
    (session / "report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    keys = ["config", "round", "seq", "started", "power", "loadavg1"] + [k for k, _, _ in C.METRICS]
    with open(session / "runs.csv", "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        wr.writeheader()
        wr.writerows(sorted(rows, key=lambda r: r["seq"]))
    if loaded:
        write_curves(session, order)
    return session / "report.md"


def print_summary(rep):
    """What run and report show of a measured session: the report's first section, then where the rest is."""
    text = rep.read_text(encoding="utf-8")
    print(text[text.index("## Summary"):text.index("## Session")] + f"Details: {cache_path_arg(rep)}")


def stop_if_failed(failed, done, planned):
    """After the report is written: a session with failed runs must not end like a good one (exit status 2)."""
    if failed:
        die(f"{failed} of {done} runs failed" + (f" ({planned - done} more not started)" if done < planned else "")
            + "; the report lists the reasons" + ("" if failed == done else " and uses only the runs that succeeded"))


# --------------------------------------------------------------------------- commands

def selected(a):
    extra = [parse_config(n) for n in (a.configs.split(",") if a.configs else [])]
    if not a.mode:
        if not extra:
            die("give --mode and/or --configs")
        return checked_cpus(available(extra))
    modes = list(C.MODES) if a.mode == "all" else a.mode.split(",")
    for m in modes:
        if m not in C.MODES:
            die(f"unknown mode {m!r}; known: {', '.join(C.MODES)}")
    axis_args = {}
    for axis, spec in C.AXES.items():
        raw = getattr(a, axis)
        if raw:
            vals = [spec["cast"](x) for x in raw.split(",")]
            for v in vals:
                if "choices" in spec and v not in spec["choices"]:
                    die(f"--{axis} {v!r}: choose from {spec['choices']}")
            axis_args[axis] = vals
    configs = expand(modes, axis_args)
    names = {c.name for c in configs}
    return checked_cpus(available(configs + [c for c in extra if c.name not in names]))


def checked_cpus(configs):
    for c in configs:
        cpu_limit(c.values["cpus"])  # stops here if this machine cannot give the app that many CPUs
    return configs


UNAVAILABLE = {}  # config -> why it was left out for this target (manifest)


def available(configs):
    """Configs whose jar variant this target can build (a lab-target.json without build_spring_aot has no saot)."""
    variants = T["build"]["variants"]
    keep = [c for c in configs if c.variant in variants and not (c.props.get("cache") == "provided" and not PROVIDED)]
    for c in configs:
        if c.variant not in variants:
            UNAVAILABLE[c.name] = f"no '{c.variant}' build for target {T['name']}"
        elif c.props.get("cache") == "provided" and not PROVIDED:
            UNAVAILABLE[c.name] = "needs --cache (an AOT cache made elsewhere)"
    no_build = [n for n, why in UNAVAILABLE.items() if why.startswith("no ")]
    if no_build:
        log(f"left out (no build for them): {', '.join(no_build)}")
    no_cache = [n for n, why in UNAVAILABLE.items() if why.startswith("needs --cache")]
    if no_cache:
        log(f"left out (no --cache given): {', '.join(no_cache)}")
    if not keep:
        die("no config left for this target")
    return keep


def cmd_list(a):
    print("modes:")
    for m, p in C.MODES.items():
        print(f"  {m:14} {p}")
    print("axes (default first):")
    for axis, spec in C.AXES.items():
        print(f"  --{axis:9} default={spec['default']!r}" + (f" choices={spec['choices']}" if "choices" in spec else "")
              + (f" only for {spec['needs']}" if "needs" in spec else ""))
    print(f"database: {DB.name} ({DB_HOW})" if DB else "database: the app's own connection (lab.py does not touch it)")
    if T.get("kind") == "project":
        print(f"target: {T['name']} ({T['file']})")
        missing = sorted({m for m, p in C.MODES.items() if p["jar"] not in T["build"]["variants"]})
        if missing:
            print(f"modes without a build for this target: {', '.join(missing)}")
    print(f"artifacts ({T['artifacts']}):")
    for v in T["build"]["variants"]:
        for p in sorted((lab_dir() / v).glob("*.stamp.json")) + sorted((lab_dir() / v / "ext").glob("*.stamp.json")):
            st_ = json.loads(p.read_text(encoding="utf-8"))
            print(f"  {rel(p)}  built {st_['built']} ({st_['build_s']} s)")


def config_arts(configs):
    """Every artifact of these configs, in build order; a provided cache carries its config's run command
    (the JVM checks the cache against that command)."""
    out = []
    for c in configs:
        for x in arts_for(c):
            if x.kind == "provided":
                x.run_cmd = launch_cmd(c)
            out.append(x)
    return out


def provided_facts(b):
    """manifest.json "provided_cache": what the JVM said about --cache for the run command (cachecheck)."""
    return getattr(b, "provided_check", None)


def cmd_build(a):
    configs, _ = supported_configs(selected(a), a.skip_unsupported)
    if not a.dry_run:
        need_env()
        need_requests(configs, 0)
    b = Builder(source_id(a.allow_dirty), java_id(), a.dry_run)
    for art in config_arts(configs):
        b.ensure(art)
    for p in b.planned:
        if p["status"] != "fresh":
            log(f"would build {p['key']} ({p['status']}) -> {p['path']}")


def machine_facts():
    return {"host": host_info(), "java": java_id()}


def plan_facts(a, configs, b, runs, warm_s):
    """What plan.py prints about a session that was not started."""
    src, power = b.src, power_source()
    stops = [missing_env_text(n) for n in targetfile.missing_env(T)]
    if why := missing_requests(configs, a.duration_s):
        stops.append(why)
    if src["dirty"] and not a.allow_dirty:
        stops.append(f"uncommitted changes in the sources of {T['name']} (commit them, or --allow-dirty for a "
                     "throwaway session)")
    if a.cmd == "run" and power not in ("AC", "n/a") and not a.allow_battery:
        stops.append(f"power source is {power} (plug in, or --allow-battery for a throwaway session)")
    built = any(p["kind"] == "jar" and p["status"] != "fresh" for p in b.planned) and not T.get("given_jar")
    return {"configs": [{"name": c.name, "mode": c.mode, "axes": c.values} for c in configs], "runs": runs,
            "duration_s": a.duration_s, "rate": a.rate, "warm_s": warm_s,
            "load": load_facts(),
            "estimate": estimate_text(len(configs) * runs, a.duration_s), "artifacts": b.planned,
            "machine": summary.machine(machine_facts()), "power": power, "loadavg1": proc_util.loadavg1(),
            "database": (f"{DB.name}, managed by this tool and reset before every start" if DB else
                         "the application's own connection; this tool does not manage or reset it, so each start "
                         "finds the data the one before it left"),
            "writes": f"{lab_dir()} (jars, caches) and {results_dir()} (results)"
                      + ("; the project's own build also writes its usual output" if built else ""),
            "stops": stops, "checked": ["no uncommitted source changes" if not src["dirty"] else
                                        "uncommitted source changes, allowed by --allow-dirty"]
            + (["power source"] if a.cmd == "run" else [])}


def missing_env_text(name):
    return f"environment variable {name} is not set, but {Path(T['file']).name} uses it"


def need_env():
    """Before anything is built or started: without a value the application or the load would not be the described one."""
    if missing := targetfile.missing_env(T):
        die("; ".join(map(missing_env_text, missing)))


def print_plan(a, configs, b, runs, warm_s, commands):
    print("\n".join(plan.lines(a.cmd, plan_facts(a, configs, b, runs, warm_s), C.MODES)))
    print("\n## Commands\n")
    if env := T.get("launch", {}).get("env"):
        print("environment: " + " ".join(f"{k}={v}" for k, v in env.items()))
    for name, cmd in commands:
        print(f"{name}: {' '.join(cmd)}")


def cmd_run(a):
    since = dt.datetime.now().isoformat(timespec="seconds")  # artifacts built from here on: built_this_session
    configs, unsupported = supported_configs(selected(a), a.skip_unsupported)
    for e in a.expect:
        m = EXPECT_RE.match(e)
        if not m:
            die(f"bad --expect {e!r}; format: 'A vs B: metric <= -30%'")
        names = {c.name for c in configs}
        for n in m.group(1, 2):
            if n not in names:
                die(f"--expect names {n!r}, which is not in this session: {sorted(names)}")
        if m.group(3) not in {k for k, _, _ in C.METRICS}:
            die(f"--expect metric {m.group(3)!r} unknown; known: {[k for k, _, _ in C.METRICS]}")
    src, java = source_id(a.allow_dirty or a.dry_run), java_id()  # a dry run lists it as a reason to stop
    warm_client = a.duration_s > 0 and not a.no_warm_client  # the load generator is the client that gets warmed
    total = len(configs) * a.runs
    if not a.dry_run:  # a dry run prints its plan
        need_env()
        need_requests(configs, a.duration_s)
        log(f"{len(configs)} configs x {a.runs} runs = {total} runs, {estimate_text(total, a.duration_s)} "
            f"(+ builds): {', '.join(c.name for c in configs)}")
    b = Builder(src, java, a.dry_run)
    warm_art = Art("jar", "plain")
    for art in [warm_art] + config_arts(configs):
        b.ensure(art)
    if a.dry_run:
        print_plan(a, configs, b, a.runs, C.WARM_INSTANCE_WARMUP_S if warm_client else 0,
                   [(c.name, launch_cmd(c)) for c in configs])
        return
    power = power_source()
    if power not in ("AC", "n/a") and not a.allow_battery:
        die(f"power source is {power}; plug in (or --allow-battery for a throwaway session)")

    bench.compile_loadgen()
    os.environ.update(db_env("run_db"))  # bench.one_run passes os.environ to the app
    session = results_dir() / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{a.label}"
    session.mkdir(parents=True)
    manifest = {
        "run_kind": "measure",
        "label": a.label, "target": T["name"], "target_file": T.get("file"), "started": dt.datetime.now().isoformat(timespec="seconds"), "runs": a.runs,
        "source": src, "java": java, "host": host_info(), "argv": sys.argv, "build_tool": b.tool_facts(),
        "settings": {**C.LOAD, "duration_s": a.duration_s, "rate": a.rate, "warm_client": warm_client,
                     "client_warmup_s": C.CLIENT_WARMUP_S, "settle": C.SETTLE,
                     "probe_path": T["probe_path"], "probe_after_ready": True},
        "db": ({**DB.facts(), "chosen": DB_HOW, "template": Art("db", "plain").path.read_text(encoding="utf-8").strip()}
               if DB else {"backend": "app", "managed_by_lab": False, "reset_between_runs": False,
                           "connection": "the app's own configuration (lab.py does not read it)"}),
        "load": load_facts(),
        "launch": T.get("launch"),  # the developer's own options, used in every training, verification and run
        "training": {"where": "this machine (see host)", "db": "lab-managed" if DB else "the app's own connection"},
        "unavailable_for_target": UNAVAILABLE,
        "expect": a.expect,
        "configs": [{"name": c.name, "mode": c.mode, "axes": c.values, "cmd": launch_cmd(c),
                     "artifacts": {x.key: b.stamp(x) for x in arts_for(c)}, "cost": config_cost(c, since, b.accepted)}
                    for c in configs],
        "failures": [],
        "unsupported_by_jvm": unsupported,  # configs left out: -XX options the JVM on PATH does not recognize
        "cpus": cpu_facts(configs),  # --cpus values: mechanism, CPUs, what a JVM started that way sees
        "provided_cache": provided_facts(b),  # --cache (mode aot-provided): the JVM's check before the runs
    }
    (session / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    lock_note(session)
    log(f"session {rel(session)} (hypotheses recorded before the first run)")

    keep_awake = proc_util.KeepAwake().__enter__()
    manifest["host"]["keep_awake"] = keep_awake.how
    warm = None
    try:
        warm_url = None
        if warm_client:
            ports = new_ports()
            wlog = session / "warm-instance.log"
            reset_db("warm_db")
            warm = subprocess.Popen(targetfile.expand_all(app_cmd([], warm_art.path, [], ports)), stdout=open(wlog, "w", encoding="utf-8"),
                                    stderr=subprocess.STDOUT, env=app_env(ports, "warm_db"), cwd=troot())
            wait_ready(warm, ports, wlog)
            log(f"warm instance on :{ports['port']}, warming it for {C.WARM_INSTANCE_WARMUP_S} s")
            run_load(ports, "--duration-s", C.WARM_INSTANCE_WARMUP_S, "--rate", 200, "--out",
                     session / "warm-instance.csv")
            warm_url = base_url(ports)
        seq = 0
        for r in range(a.runs):
            k = r % len(configs)
            for cfg in configs[k:] + configs[:k]:
                seq += 1
                if warm and warm.poll() is not None:
                    die("warm instance died; see warm-instance.log")
                run_dir = session / cfg.name / f"run-{r + 1}"
                info = {"config": cfg.name, "round": r + 1, "seq": seq,
                        "started": dt.datetime.now().isoformat(timespec="seconds"),
                        "power": power_source(), "loadavg1": proc_util.loadavg1()}
                ns = SimpleNamespace(port=0, cwd=str(troot()), duration_s=a.duration_s, rate=a.rate,
                                     concurrency=C.LOAD["concurrency"], loadgen_args="",
                                     loadgen_extra=load_args() if a.duration_s > 0 else [],
                                     port_env=T.get("port_env"), mgmt_port=bool(T.get("management_port_arg")),
                                     env=T.get("launch", {}).get("env", {}),
                                     loadgen_jvm_opts="-Xmx256m -XX:+UseSerialGC", client_warmup_url=warm_url,
                                     client_warmup_s=C.CLIENT_WARMUP_S, probe_path=T["probe_path"],
                                     probe_headers=targetfile.resolved(T.get("headers", {})), ready_path=T["ready_path"], poll_ms=5, rss_interval=0.5, timeout_s=120,
                                     app_cpus=(cpu_limit(cfg.values["cpus"]) or {}).get("app"),
                                     loadgen_cpus=(cpu_limit(cfg.values["cpus"]) or {}).get("rest"))
                try:
                    reset_db("run_db")
                    bench.one_run(ns, launch_cmd(cfg), run_dir)
                    info["status"] = "ok"
                except Exception as e:  # keep going; the report lists failures
                    run_dir.mkdir(parents=True, exist_ok=True)
                    info["status"] = "failed"
                    info["error"] = str(e)[:500]
                    manifest["failures"].append(f"{cfg.name} run {r + 1}: {str(e).splitlines()[0]}")
                    log(f"[{seq}/{total}] {cfg.name} run {r + 1}: FAILED: {e}")
                (run_dir / "lab.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
                if info["status"] == "ok":
                    log(f"[{seq}/{total}] {cfg.name} run {r + 1}: {run_line(read_metrics(run_dir))}"
                        + ("" if info["power"] in ("AC", "n/a") else f"  !! power={info['power']}"))
            if nothing_works(r + 1, len(configs), len(manifest["failures"])) and seq < total:
                log(f"every run of the first {r + 1} rounds failed: not starting the others")
                break
    finally:
        if warm and warm.poll() is None:
            warm.terminate()
            warm.wait(30)
        keep_awake.__exit__(None, None, None)
        manifest["finished"] = dt.datetime.now().isoformat(timespec="seconds")
        (session / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print_summary(write_report(session))
    stop_if_failed(len(manifest["failures"]), seq, total)


def diag_cmd(cfg, out_rel, ports=None):
    """launch_cmd with the diagnostic options right after "java" (they change no other option)."""
    cmd = launch_cmd(cfg)
    cmd = [cmd[0], *diagnose.jvm_flags(out_rel, cfg.props.get("cache")), *cmd[1:]]
    return [sub_ports(x, ports) for x in cmd] if ports else cmd


def provided_lines(manifest):
    """Report line for a --cache run: which file, its sha256 and size, and the JVM's answer checked before the runs."""
    cost = next((v for c in manifest.get("configs", []) for v in (c.get("cost") or {}).values()
                 if v.get("kind") == "provided"), None)
    if not cost:
        return []
    check = (manifest.get("provided_cache") or {}).get("check") or {}
    return [f"- provided cache (--cache, not built here): {cost['path']}, {cost.get('size_mb')} MB, "
            f"sha256 {cost.get('sha256')}, mtime {cost.get('mtime')}; JVM check before the runs: "
            f"{check.get('verdict', 'not recorded')}; -XX:AOTMode=on start: "
            f"{(manifest.get('provided_cache') or {}).get('aotmode_on', 'not recorded')}"]


def diag_header(manifest):
    s = manifest["settings"]
    return [f"- started {manifest['started']}, finished {manifest.get('finished', '–')}",
            f"- commit {manifest['source']['head'][:10]}{' (DIRTY)' if manifest['source']['dirty'] else ''}, "
            f"JDK: {next((l for l in manifest['java'].splitlines() if not l.startswith('Picked up')), '?')}",
            f"- host: {manifest['host'].get('machdep.cpu.brand_string', manifest['host']['machine'])}, "
            f"{manifest['host']['cpus']} cpus",
            f"- one start per config; load after ready: {s['duration_s']} s at {s['rate']} req/s "
            f"(cold load generator, no warm instance)",
            db_line(manifest.get("db")), *target_lines(manifest), *provided_lines(manifest),
            *[cpu_line(n, f) for n, f in manifest.get("cpus", {}).items()], *unsupported_lines(manifest)]


def unsupported_lines(manifest):
    """Configs left out with --skip-unsupported: the -XX options the JVM on PATH did not recognize."""
    return [f"- left out: {name} (this JVM does not recognize -XX:{', -XX:'.join(flags)})"
            for name, flags in (manifest.get("unsupported_by_jvm") or {}).items()]


def cmd_diagnose(a):
    since = dt.datetime.now().isoformat(timespec="seconds")
    configs, unsupported = supported_configs(selected(a), a.skip_unsupported)
    known = doctor.jvm_flags("java") or set()
    missing = [n for n in doctor.xx_names(diagnose.jvm_flags("x")) if n not in known]
    if missing:
        die(f"the JVM on PATH does not recognize the diagnostic options -XX:{', -XX:'.join(missing)}")
    src, java = source_id(a.allow_dirty or a.dry_run), java_id()
    if not a.dry_run:
        need_env()
        need_requests(configs, a.duration_s)
    b = Builder(src, java, a.dry_run)
    for art in config_arts(configs):
        b.ensure(art)
    stamp = f"{dt.datetime.now():%Y%m%d-%H%M%S}-diag-{a.label}"
    if a.dry_run:
        print_plan(a, configs, b, 1, 0, [(c.name, diag_cmd(c, rel(results_dir() / stamp / c.name))) for c in configs])
        return
    bench.compile_loadgen()
    session = results_dir() / stamp
    session.mkdir(parents=True)
    lock_note(session)
    manifest = {
        "run_kind": "diagnose", "label": a.label, "target": T["name"], "target_file": T.get("file"),
        "started": dt.datetime.now().isoformat(timespec="seconds"), "source": src, "java": java,
        "build_tool": b.tool_facts(),
        "host": host_info(), "argv": sys.argv,
        "settings": {"duration_s": a.duration_s, "rate": a.rate, "warm_client": False,
                     "jfr": "jcmd JFR.start settings=profile after ready, JFR.stop after load"},
        "db": ({**DB.facts(), "chosen": DB_HOW, "template": Art("db", "plain").path.read_text(encoding="utf-8").strip()}
               if DB else {"backend": "app", "managed_by_lab": False, "reset_between_runs": False,
                           "connection": "the app's own configuration (lab.py does not read it)"}),
        "load": load_facts(),
        "launch": T.get("launch"),
        "unavailable_for_target": UNAVAILABLE,
        "configs": [{"name": c.name, "mode": c.mode, "axes": c.values,
                     "cmd": diag_cmd(c, rel(session / c.name)),
                     "artifacts": {x.key: b.stamp(x) for x in arts_for(c)}, "cost": config_cost(c, since, b.accepted)}
                    for c in configs],
        "failures": [],
        "unsupported_by_jvm": unsupported,
        "cpus": cpu_facts(configs),
        "provided_cache": provided_facts(b),
    }
    (session / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    log(f"diagnosis session {rel(session)}: {len(configs)} config(s), one start each")
    keep_awake = proc_util.KeepAwake().__enter__()
    manifest["host"]["keep_awake"] = keep_awake.how
    try:
        for i, cfg in enumerate(configs, 1):
            out = session / cfg.name
            ports = new_ports()
            lim = cpu_limit(cfg.values["cpus"]) or {}

            def load(ports=ports, out=out, lim=lim):
                if a.duration_s > 0:
                    r = run_load(ports, "--duration-s", a.duration_s, "--rate", a.rate, "--out", out / "load.csv",
                                 cpus=lim.get("rest"))
                    if r["errors"]:
                        log(f"  {out.name}: load: failed {bench.failed_text(r)}")
            try:
                reset_db("run_db")
                marks = diagnose.run_one(diag_cmd(cfg, rel(out), ports), out,
                                         lambda p, ports=ports, out=out: wait_ready(p, ports, out / "app.log"),
                                         load, cpus=lim.get("app"), env=app_env(ports, "run_db"), cwd=troot(),
                                         secrets={n: os.environ[n] for n in targetfile.named_env(T)})
                f = diagnose.facts(out, marks)
                (out / "facts.json").write_text(json.dumps(f, indent=1), encoding="utf-8")
                kinds = f["classes"].get("by_phase_and_kind", {}).get("until_ready", {})
                log(f"[{i}/{len(configs)}] {cfg.name}: classes until ready {sum(kinds.values())} "
                    f"(cache {kinds.get('cache', 0)}), JFR {'on' if marks.get('jfr_start', {}).get('ok') else 'OFF'}")
            except Exception as e:  # keep going; the report lists failures
                out.mkdir(parents=True, exist_ok=True)
                manifest["failures"].append(f"{cfg.name}: {str(e).splitlines()[0]}")
                log(f"[{i}/{len(configs)}] {cfg.name}: FAILED: {e}")
    finally:
        keep_awake.__exit__(None, None, None)
        manifest["finished"] = dt.datetime.now().isoformat(timespec="seconds")
        (session / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    rep = diagnose.write_report(session, diag_header(manifest))
    log(f"report: {rel(rep)}")
    print(rep.read_text(encoding="utf-8"))
    stop_if_failed(len(manifest["failures"]), len(configs), len(configs))


def target_of_session(a):
    """report: the target the session was measured with (sessions before profiles were bench-app)."""
    try:
        m = json.loads((Path(a.session) / "manifest.json").read_text(encoding="utf-8"))
        return m.get("target_file") or m.get("target", DEFAULT_TARGET)
    except (OSError, ValueError):
        return DEFAULT_TARGET


def target_lines(m):
    """Facts of a lab-target.json session (none for bench-app sessions)."""
    if not m.get("target_file"):
        return []
    ld = m.get("load", {})
    out = [f"- target file: {m['target_file']}",
           "- requests: none in the target file" if ld.get("requests") == 0 else
           f"- requests: {ld.get('requests')} from the target file, writes: "
           + (f"yes ({ld['write_share']:.0%} of requests)" if ld.get("writes") else "no"),
           "- caches trained on this machine, against the app's own database"
           + ("" if ld.get("requests") == 0 else ", with the requests above")]
    if m.get("launch") and any(m["launch"].values()):
        out.append(f"- developer launch options (in every training and run): {json.dumps(m['launch'])}")
    if m.get("unavailable_for_target"):
        out.append("- left out: " + "; ".join(f"{n} ({why})" for n, why in m["unavailable_for_target"].items()))
    return out


def db_line(db):
    if not db:
        return "- database: (not recorded)"
    if db.get("backend") == "app":
        return "- database: the app's own connection; not managed or reset by lab.py (runs and training share its data)"
    if db.get("backend", "postgres") == "postgres":  # sessions before labdb recorded no backend
        where = f"Postgres {db['server']} in a container ({db['docker_cpus']} cpus)"
    else:
        where = f"{db['backend']} {db['server']}, {db.get('where', '')}"
    return (f"- database: {where}, restored from template before every run: {db['template']}"
            + (f"; backend chosen: {db['chosen']}" if db.get("chosen") else ""))


def run_kind(manifest):
    """measure | diagnose; sessions before run_kind: measure (diagnosis sessions of PR 12 said "kind": "diagnosis")."""
    return manifest.get("run_kind") or ("diagnose" if manifest.get("kind") == "diagnosis" else "measure")


def cmd_report(a):
    session = Path(a.session).resolve()
    m = json.loads((session / "manifest.json").read_text(encoding="utf-8"))
    if run_kind(m) == "diagnose":
        if a.expect:
            die("--expect compares timings; a diagnosis session has none")
        print(diagnose.write_report(session, diag_header(m)).read_text(encoding="utf-8"))
    else:
        print_summary(write_report(session, a.expect))


LOCK = None  # proc.MachineLock held by build/run/diagnose (one session at a time on this machine)


def lock_path():
    """Per user, outside every checkout: two clones of the skill (or two service folders) share it."""
    return Path(os.environ.get("LAB_LOCK_DIR") or Path(tempfile.gettempdir()) / "jvm-startup-warmup") / "lab.lock"


def take_lock(a):
    """build/run/diagnose build artifacts and measure: a second one at the same time would share artifacts and
    CPUs with the first. Stops with the facts of the session that holds the lock."""
    global LOCK
    LOCK = proc_util.MachineLock(lock_path())
    info = {"pid": os.getpid(), "started": dt.datetime.now().isoformat(timespec="seconds"),
            "command": " ".join(["lab.py", *sys.argv[1:]]), "target": T["name"], "folder": str(troot())}
    if LOCK.acquire(info):
        return
    h = LOCK.holder()
    LOCK = None
    facts = [f"  {k}: {h[k]}" for k in ("pid", "started", "command", "target", "folder", "session") if h.get(k)]
    die("another lab.py session is running on this machine (lock " + str(lock_path()) + "):\n"
        + ("\n".join(facts) if facts else "  (it has not written its details yet)")
        + "\nWait for it to finish, or stop it.")


def lock_note(session):
    if LOCK:
        LOCK.update({"session": str(session)})


def _sigterm(signum, frame):
    raise SystemExit(f"stopped by signal {signum}")  # runs the finally blocks: app, warm instance, caffeinate


def main():
    proc_util.utf8_stdout()
    if sys.argv[1:2] == ["doctor"]:  # facts without running anything: same CLI, see scripts/doctor.py
        import doctor
        sys.exit(doctor.main(sys.argv[2:]))
    signal.signal(signal.SIGTERM, _sigterm)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="facts without starting the application: machine, JDK flags, jar, start command, cache")
    p = sub.add_parser("list", help="show modes, axes and built artifacts")
    p.add_argument("--target", default=DEFAULT_TARGET, help=TARGET_HELP)
    for name in ("build", "run", "diagnose"):
        p = sub.add_parser(name, help={"build": "build the artifacts the configs need (jar, layout, CDS archive, AOT cache)",
                                       "run": "build if needed, then time every config over fresh JVMs; writes report.md",
                                       "diagnose": "one start per config with class/JIT/cache logging and JFR: "
                                                   "counts and lists, no timings"}[name])
        p.add_argument("--target", default=DEFAULT_TARGET, help=TARGET_HELP)
        p.add_argument("--db", choices=labdb.NAMES,
                       help="database backend; default: the saved choice, else postgres if Docker answers, else h2")
        p.add_argument("--mode", help="comma list of modes, or 'all' (cross product with the axis options)")
        p.add_argument("--configs", help="extra configs by name, e.g. saot-trained+w300+c1,saot-trained+noprof")
        for axis, spec in C.AXES.items():
            p.add_argument(f"--{axis}", help=f"comma list (default {spec['default']})")
        p.add_argument("--cache", help="mode aot-provided: an AOT cache made elsewhere (checked with the run command first)")
        p.add_argument("--allow-dirty", action="store_true", help="allow uncommitted app sources (throwaway sessions)")
        p.add_argument("--maven", help="Maven to build with: mvn file or Maven home (default: mvn on PATH, "
                                       "else the project's mvnw)")
        p.add_argument("--dry-run", action="store_true", help="print the plan and build or run nothing")
        p.add_argument("--skip-unsupported", action="store_true",
                       help="leave out configs that use -XX options the JVM on PATH does not recognize")
        if name == "diagnose":
            p.add_argument("--label", default="session", help="suffix of the session folder name")
            p.add_argument("--duration-s", type=int, default=C.LOAD["duration_s"], help="load after ready (0 = none)")
            p.add_argument("--rate", type=float, default=C.LOAD["rate"], help="requests/second during the load")
        if name == "run":
            p.add_argument("--runs", type=int, default=5, help="fresh JVM starts per config (default 5)")
            p.add_argument("--label", default="session", help="suffix of the session folder name")
            p.add_argument("--expect", action="append", default=[],
                           help="pre-registered hypothesis, e.g. 'saot-trained+w300 vs saot-trained: s0_p99 <= -30%%'")
            p.add_argument("--duration-s", type=int, default=C.LOAD["duration_s"],
                           help=f"load after ready per run, seconds; 0 = startup only (default {C.LOAD['duration_s']})")
            p.add_argument("--rate", type=float, default=C.LOAD["rate"],
                           help=f"requests/second during the load (default {C.LOAD['rate']:g})")
            p.add_argument("--no-warm-client", action="store_true", help="old method: cold load generator")
            p.add_argument("--allow-battery", action="store_true",
                           help="run on battery power (refused otherwise: timings on battery are not comparable)")
    p = sub.add_parser("report", help="rebuild report.md for a session")
    p.add_argument("session", help="the session folder")
    p.add_argument("--expect", action="append", default=[], help="post-hoc hypothesis (marked as such)")
    a = ap.parse_args()
    use_target(getattr(a, "target", None) or target_of_session(a))
    global PROVIDED, MAVEN
    PROVIDED = getattr(a, "cache", None)
    MAVEN = getattr(a, "maven", None)
    if MAVEN and "error" in (mv := buildtool.pick_maven(MAVEN)):
        die(mv["error"])
    if a.cmd in ("build", "run", "diagnose") and not a.dry_run:
        take_lock(a)  # before the database: a second session must not start or reset it either
    if a.cmd != "report":
        try:
            use_db(getattr(a, "db", None), persist=a.cmd != "list" and not getattr(a, "dry_run", False))
        except RuntimeError as e:
            die(str(e))
    try:
        {"list": cmd_list, "build": cmd_build, "run": cmd_run, "diagnose": cmd_diagnose, "report": cmd_report}[a.cmd](a)
    except RuntimeError as e:  # raised with the cause in its text (a build, a start or a load that failed)
        die(str(e))
    finally:
        if DB:
            DB.close()  # stops an H2 server this invocation started
        if LOCK:
            LOCK.release()


if __name__ == "__main__":
    main()
