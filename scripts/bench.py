#!/usr/bin/env python3
"""
Startup / warmup / memory benchmark for any command that starts the bench app.

    scripts/bench.py --name plain -- java -jar assets/bench-app/target/bench-app.jar

Every run:
  1. launches the command (env PORT=<port>), clock starts just before exec
  2. polls the app every few ms and records
       port_open_ms        first HTTP response of any kind
       ready_ms            first 200 from the readiness probe (--ready-path),
                           i.e. after ApplicationRunners (e.g. self-warmup) are done
       first_ok_ms         first 200 from a business endpoint (--probe-path), polled
                           only after ready: what the first user request sees behind
                           a Kubernetes readiness gate (it never races a self-warmup)
       first_latency_ms    how long that first successful request took (cold path)
     and parses the app's own BENCH_READY log line (JVM uptime at ready).
  3. samples RSS of the whole process tree (--rss-interval) until the end
  4. optional fixed-rate load (--duration-s > 0) with assets/loadgen/LoadGen.java,
     giving p50/p90/p99/max per second -> the warmup curve
  5. stops the process group

Results go to results/<name>/<timestamp>/ (run-N/ + summary.json).
Only the Python standard library is used. Works on Linux, macOS and Windows.
"""
import argparse
import datetime as dt
import json
import os
import platform
import re
import shlex
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import proc as proc_util  # noqa: E402  (start/stop, memory, host state per OS)
import targetfile  # noqa: E402
from summary import answers_text  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOADGEN_SRC = ROOT / "assets" / "loadgen" / "LoadGen.java"
LOADGEN_OUT = ROOT / "assets" / "loadgen" / "target"

READY_RE = re.compile(r"BENCH_READY jvmUptimeMs=(\d+) springReadyMs=(-?\d+) pid=(\d+)")
STARTED_RE = re.compile(r"Started \S+ in ([\d.]+) seconds \(process running for ([\d.]+)\)")
# Spring CRaC restore prints e.g. "Spring-managed lifecycle restart completed (restored JVM running for 60 ms)"
RESTORED_RE = re.compile(r"restored JVM running for (\d+) ms")


def ms_since(t0):
    return round((time.monotonic() - t0) * 1000, 1)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer (its status is returned): the first request of an application with a login page
    would otherwise measure that page."""

    def redirect_request(self, *args, **kw):
        return None


NO_REDIRECT = urllib.request.build_opener(NoRedirect)


def http_get(url, timeout=2.0, headers=None, follow=True):
    """Returns (status or None, elapsed_ms). Status None = no HTTP answer (refused/reset/timeout)."""
    start = time.monotonic()
    try:
        opener = urllib.request.urlopen if follow else NO_REDIRECT.open
        with opener(urllib.request.Request(url, headers=headers or {}), timeout=timeout) as r:
            r.read()
            return r.status, (time.monotonic() - start) * 1000
    except urllib.error.HTTPError as e:
        return e.code, (time.monotonic() - start) * 1000
    except (urllib.error.URLError, ConnectionError, OSError):
        return None, (time.monotonic() - start) * 1000


def tree_rss_kb(root_pid):
    """Resident memory (KiB) of root_pid and its descendants: RSS on Linux/macOS, working set on Windows."""
    return proc_util.tree_memory_kb(root_pid)


class RssSampler(threading.Thread):
    def __init__(self, pid, t0, interval):
        super().__init__(daemon=True)
        self.pid, self.t0, self.interval = pid, t0, interval
        self.samples = []  # (t_ms, rss_kb)
        self.stop_evt = threading.Event()

    def run(self):
        while not self.stop_evt.is_set():
            kb = tree_rss_kb(self.pid)
            if kb is not None:
                self.samples.append((ms_since(self.t0), kb))
            self.stop_evt.wait(self.interval)

    def at(self, t_ms):
        """Last sample taken at or before t_ms."""
        best = None
        for t, kb in self.samples:
            if t <= t_ms:
                best = kb
        return best


def compile_loadgen():
    cls = LOADGEN_OUT / "LoadGen.class"
    if cls.exists() and cls.stat().st_mtime >= LOADGEN_SRC.stat().st_mtime:
        return
    LOADGEN_OUT.mkdir(parents=True, exist_ok=True)
    # --release: the classes stay in the folder and must still run when the next session uses an older JDK
    subprocess.run(["javac", "--release", "21", "-d", str(LOADGEN_OUT), str(LOADGEN_SRC)], check=True)


def load_result(stdout):
    """LoadGen's last line. A load of which every request failed measured and trained nothing: that is an error."""
    r = json.loads(stdout.strip().splitlines()[-1])
    if r["requests"] and r["errors"] == r["requests"]:
        raise RuntimeError(f"every request of the load failed: {failed_text(r)}")
    return r


def failed_text(r):
    """'12 of 12000 requests (answers: HTTP 200: 11988, HTTP 401: 12)' of a LoadGen result."""
    return f"{r['errors']} of {r['requests']} requests (answers: {answers_text(r['answers'])})"


def stop(proc, grace_s=10):
    """Graceful stop, then kill after grace_s. Returns how it ended (see proc.stop)."""
    return proc_util.stop(proc, grace_s)


def one_run(args, cmd, run_dir):
    run_dir.mkdir(parents=True, exist_ok=True)
    port = args.port or free_port()
    base = f"http://127.0.0.1:{port}"
    # {port} / {mgmt_port} in the command, the environment and a ready URL are filled in here
    ports = {"port": port}
    if getattr(args, "mgmt_port", False):
        ports["mgmt_port"] = free_port()

    def sub(text):
        for k, v in ports.items():
            text = text.replace("{" + k + "}", str(v))
        return text

    cmd = [sub(c) for c in cmd]
    env = dict(os.environ, **{k: targetfile.expand(sub(v)) for k, v in getattr(args, "env", {}).items()})
    port_env = getattr(args, "port_env", "PORT")  # None: the port is passed as an argument in cmd
    if port_env:
        env[port_env] = str(port)
    ready_url = sub(args.ready_path) if args.ready_path.startswith("http") else base + args.ready_path
    log_path = run_dir / "app.log"
    res = {"port": port, **({"mgmt_port": ports["mgmt_port"]} if "mgmt_port" in ports else {})}
    if getattr(args, "app_cpus", None):  # lab.py --cpus: the CPUs each side was bound to
        res["cpus"] = {"app": args.app_cpus, "loadgen": getattr(args, "loadgen_cpus", None) or None}

    # Optional warm client: LoadGen starts before the app, warms its own JIT and
    # HttpClient against another (already warm) instance, then waits for "go".
    lg_cmd = ["java", "-cp", str(LOADGEN_OUT), *shlex.split(args.loadgen_jvm_opts), "LoadGen",
              "--url", base, "--duration-s", str(args.duration_s), "--rate", str(args.rate),
              "--concurrency", str(args.concurrency), "--out", str(run_dir / "warmup.csv"),
              *shlex.split(args.loadgen_args), *getattr(args, "loadgen_extra", [])]
    warm_lg = None
    lg_cpus = getattr(args, "loadgen_cpus", None)  # lab.py --cpus: the CPUs the app is not bound to
    if args.duration_s > 0 and args.client_warmup_url:
        lg_cmd += ["--client-warmup-url", args.client_warmup_url, "--client-warmup-s", str(args.client_warmup_s)]
        warm_lg = proc_util.popen(lg_cmd, lg_cpus, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        line = warm_lg.stdout.readline()
        if line.strip() != "CLIENT_WARM":
            warm_lg.kill()
            raise RuntimeError("loadgen client warmup failed:\n" + line + warm_lg.stderr.read())
        res["client_warmup_s"] = args.client_warmup_s

    with open(log_path, "wb") as log:
        t0 = time.monotonic()
        proc = proc_util.popen(targetfile.expand_all(cmd), getattr(args, "app_cpus", None), stdout=log, stderr=subprocess.STDOUT, env=env,
                               cwd=args.cwd or None, **proc_util.spawn_kwargs())
        sampler = RssSampler(proc.pid, t0, args.rss_interval)
        sampler.start()
        try:
            deadline = t0 + args.timeout_s
            status = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"app exited with {proc.returncode}; see {log_path}")
                if "ready_ms" not in res:
                    status, _ = http_get(ready_url)
                    if status is not None and "port_open_ms" not in res:
                        res["port_open_ms"] = ms_since(t0)
                    if status == 200:
                        res["ready_ms"] = ms_since(t0)
                if "ready_ms" in res:  # cold request only once traffic would be routed
                    status, lat = http_get(base + args.probe_path, headers=getattr(args, "probe_headers", None), follow=False)
                    if status == 200:
                        res["first_ok_ms"] = ms_since(t0)
                        res["first_latency_ms"] = round(lat, 1)
                        break
                time.sleep(args.poll_ms / 1000)
            else:
                if "ready_ms" in res:
                    raise RuntimeError(f"ready after {res['ready_ms']:.0f} ms, but the first request GET {args.probe_path} "
                                       f"did not answer 200 within {args.timeout_s}s (last: "
                                       f"{f'HTTP {status}' if status else 'no answer'}); see {log_path}")
                raise RuntimeError(f"app not ready within {args.timeout_s}s; see {log_path}")

            # Let the RSS sampler catch up, then record memory right after startup.
            time.sleep(args.rss_interval)
            res["rss_ready_mb"] = round((sampler.at(ms_since(t0)) or 0) / 1024, 1)

            if args.duration_s > 0:
                res["load_start_ms"] = ms_since(t0)
                if warm_lg:
                    out, err = warm_lg.communicate("go\n")
                    lg = subprocess.CompletedProcess(lg_cmd, warm_lg.returncode, out, err)
                    warm_lg = None
                else:
                    lg = proc_util.run(lg_cmd, lg_cpus, capture_output=True, text=True, errors="replace")
                if lg.returncode != 0:
                    raise RuntimeError("loadgen failed:\n" + lg.stderr)
                res["load"] = load_result(lg.stdout)
                res["rss_after_load_mb"] = round((sampler.at(ms_since(t0)) or 0) / 1024, 1)
        finally:
            sampler.stop_evt.set()
            res["stop"] = stop(proc)
            if warm_lg and warm_lg.poll() is None:
                warm_lg.kill()
            sampler.join()

    text = log_path.read_text(errors="replace")
    if m := READY_RE.search(text):
        res["jvm_uptime_at_ready_ms"] = int(m.group(1))
        res["spring_ready_ms"] = int(m.group(2))
    if m := STARTED_RE.search(text):
        res["spring_started_s"] = float(m.group(1))
        res["process_running_s"] = float(m.group(2))
    if m := RESTORED_RE.search(text):
        res["crac_restored_ms"] = int(m.group(1))
    if sampler.samples:
        res["rss_peak_mb"] = round(max(kb for _, kb in sampler.samples) / 1024, 1)
    res["memory_metric"] = proc_util.memory_metric()  # rss_* fields: RSS (Linux/macOS) or working set (Windows)
    with open(run_dir / "rss.csv", "w", encoding="utf-8") as f:
        f.write("t_ms,rss_mb\n")
        for t, kb in sampler.samples:
            f.write(f"{t},{kb / 1024:.1f}\n")
    (run_dir / "run.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
    return res


def summarize(runs):
    keys = sorted({k for r in runs for k, v in r.items() if isinstance(v, (int, float)) and k != "port"})
    out = {}
    for k in keys:
        vals = [r[k] for r in runs if k in r]
        out[k] = {"median": statistics.median(vals), "min": min(vals), "max": max(vals), "n": len(vals)}
    load = [r["load"] for r in runs if "load" in r]
    for k in ("p50_ms", "p99_ms", "max_ms", "errors", "requests"):
        vals = [l[k] for l in load if k in l]
        if vals:
            out["load_" + k] = {"median": statistics.median(vals), "min": min(vals), "max": max(vals), "n": len(vals)}
    return out


def java_version():
    try:
        p = subprocess.run(["java", "-XshowSettings:properties", "-version"], capture_output=True, text=True)
        props = dict(re.findall(r"^\s+(java\.(?:vm\.)?version|java\.vendor) = (.*)$", p.stderr, re.M))
        return props
    except OSError:
        return {}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", required=True, help="label for this configuration, e.g. plain, cds, aot-cache")
    ap.add_argument("--runs", type=int, default=3, help="number of fresh-process runs (default 3)")
    ap.add_argument("--duration-s", type=int, default=60, help="load phase per run in seconds; 0 = startup only")
    ap.add_argument("--rate", type=float, default=200, help="open-loop requests/second (0 = closed loop)")
    ap.add_argument("--concurrency", type=int, default=16, help="workers when --rate 0")
    ap.add_argument("--probe-path", default="/api/products/1", help="business endpoint for first_ok_ms")
    ap.add_argument("--ready-path", default="/actuator/health/readiness", help="readiness endpoint")
    ap.add_argument("--poll-ms", type=float, default=5, help="poll interval during startup")
    ap.add_argument("--rss-interval", type=float, default=0.5, help="RSS sample interval in seconds")
    ap.add_argument("--timeout-s", type=int, default=120)
    ap.add_argument("--port", type=int, default=0, help="fixed port (default: random free port, passed as $PORT)")
    ap.add_argument("--cwd", default=None, help="working directory for the command")
    ap.add_argument("--loadgen-args", default="", help="extra LoadGen args, e.g. '--max-in-flight 256'")
    ap.add_argument("--client-warmup-url", default=None,
                    help="URL of an already warm instance; LoadGen warms its own JVM against it before the app starts")
    ap.add_argument("--client-warmup-s", type=int, default=20, help="client warmup length in seconds")
    ap.add_argument("--loadgen-jvm-opts", default="-Xmx256m -XX:+UseSerialGC", help="JVM options for LoadGen")
    ap.add_argument("--out", default=str(ROOT / "results"))
    ap.add_argument("command", nargs=argparse.REMAINDER, help="-- command that starts the app")
    args = ap.parse_args()

    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        ap.error("missing command, e.g.: -- java -jar assets/bench-app/target/bench-app.jar")
    if args.duration_s > 0:
        compile_loadgen()

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out) / args.name / stamp
    runs = []
    for i in range(1, args.runs + 1):
        r = one_run(args, cmd, out_dir / f"run-{i}")
        runs.append(r)
        load = r.get("load", {})
        print(f"[{args.name}] run {i}/{args.runs}: ready={r.get('ready_ms')}ms "
              f"first_ok={r.get('first_ok_ms')}ms (cold req {r.get('first_latency_ms')}ms) "
              f"rss@ready={r.get('rss_ready_mb')}MB peak={r.get('rss_peak_mb')}MB"
              + (f" load p99={load.get('p99_ms')}ms errors={load.get('errors')}" if load else ""),
              flush=True)

    summary = {
        "name": args.name,
        "command": cmd,
        "settings": {k: getattr(args, k) for k in ("runs", "duration_s", "rate", "concurrency", "probe_path", "ready_path",
                                                   "client_warmup_url", "client_warmup_s")},
        "host": {"os": platform.platform(), "machine": platform.machine(), "cpus": os.cpu_count(),
                 "python": platform.python_version(), "java_on_path": java_version()},
        "git": subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True).stdout.strip() or None,
        "stats": summarize(runs),
        "runs": runs,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"results: {out_dir}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(f"error: {e}")
