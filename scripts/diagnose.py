"""
Diagnosis run (lab.py diagnose): what the JVM did, not how long it took.

One start per config with diagnostic output switched on, the same load as a measured run, then facts read
from that output:

  class-load.log   -Xlog:class+load        which classes were loaded and where each came from ("source:")
  aot.log          -Xlog:aot / -Xlog:cds   warnings and errors about the cache (configs with a cache only)
  compilation.xml  -XX:+LogCompilation     every JIT compilation (tier, compiler), deoptimizations
  recording.jfr    JFR, started with jcmd AFTER the app is ready: -XX:StartFlightRecording at startup adds
                   the jdk.jfr module, the module graph no longer matches the training run and the JVM does
                   not map the AOT cache at all (measured with JDK 25, see references/HARNESS.md "Diagnosis run").

These options change timings, so a diagnosis session reports counts and lists, never durations. Nothing here
says what a number means: the agent interprets it. The split points ("ready", "load end") are JVM uptimes
taken from the logs themselves; they are kept in facts.json only to place events in a phase.

The run itself (run_one) knows nothing about lab.py targets: it gets a command, a readiness check and a load
function, so the unit tests drive it with a tiny program.
"""
import json
import os
import re
import shutil
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path

import proc as proc_util
import targetfile  # noqa: E402

CLASS_LOG = "class-load.log"
AOT_LOG = "aot.log"
COMP_LOG = "compilation.xml"
JFR_FILE = "recording.jfr"
JFR_NAME = "lab-diagnose"
BUCKET_S = 10           # JIT compilations during load are counted per BUCKET_S seconds of uptime
LATE_METHODS = 30       # at most this many methods listed from the last bucket
TOP_GROUPS = 15         # rows per table in report.md (facts.json keeps everything)

UPTIME_RE = re.compile(r"^\[(\d+(?:\.\d+)?)s\]")
CLASS_RE = re.compile(r"^\[(\d+(?:\.\d+)?)s\]\[[^\]]*\]\[class,load\s*\] (\S+) source: (.*)$")
ATTR_RE = re.compile(r"(\w+)='([^']*)'")


def jvm_flags(rel_dir, cache_kind=None):
    """Diagnostic JVM options. rel_dir: the output folder RELATIVE to the app's working directory, with '/':
    -Xlog splits its argument at ':', so a Windows drive letter ("C:") in an absolute path would break it."""
    d = str(rel_dir).replace("\\", "/")
    flags = [f"-Xlog:class+load=info:file={d}/{CLASS_LOG}:uptime,level,tags",
             "-XX:+UnlockDiagnosticVMOptions", "-XX:+LogCompilation", f"-XX:LogFile={d}/{COMP_LOG}"]
    tag = {"aot": "aot", "provided": "aot", "cds": "cds"}.get(cache_kind)
    if tag:
        flags.append(f"-Xlog:{tag}*=warning:file={d}/{AOT_LOG}:uptime,level,tags")
    return flags


# --------------------------------------------------------------------------- the run

_TOOLS = {}


def jdk_tool(name):
    """A JDK tool (jcmd, jfr) of the JDK whose `java` is on PATH: <java.home>/bin/<name>, asked from that JVM.
    PATH alone is not enough: macOS puts only launcher stubs in /usr/bin, and there is no /usr/bin/jfr."""
    if name not in _TOOLS:
        home = None
        try:
            p = subprocess.run(["java", "-XshowSettings:properties", "-version"], capture_output=True, text=True,
                               errors="replace", timeout=60)
            m = re.search(r"^\s*java\.home = (.+?)\s*$", p.stderr + p.stdout, re.M)
            home = m.group(1) if m else None
        except (OSError, subprocess.SubprocessError):
            pass
        exe = name + (".exe" if os.name == "nt" else "")
        cand = Path(home) / "bin" / exe if home else None
        _TOOLS[name] = str(cand) if cand and cand.is_file() else (shutil.which(name) or name)
    return _TOOLS[name]


def last_uptime(path):
    """Uptime (s) of the last complete line of a -Xlog file, or None."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(text.splitlines()):
        m = UPTIME_RE.match(line)
        if m:
            return float(m.group(1))
    return None


def jcmd(pid, *args, timeout=120):
    """(ok, output) of jcmd <pid> args; never raises (a failed diagnostic step is a fact, not a crash)."""
    try:
        p = subprocess.run([jdk_tool("jcmd"), str(pid), *args], capture_output=True, text=True, errors="replace",
                           timeout=timeout)
        out = "\n".join(l for l in (p.stdout + p.stderr).splitlines() if not l.startswith("Picked up "))
        return p.returncode == 0 and "Exception" not in out, out.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)


def vm_uptime(pid):
    ok, out = jcmd(pid, "VM.uptime")
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*s", out) if ok else None
    return float(m.group(1).replace(",", ".")) if m else None


# JFR events that hold command lines, options, system properties or environment variables: of the application, of the
# processes it starts, and (SystemProcess) of every process on the machine. None of them is read here; the launch command
# is in manifest.json. A JDK can have others: remove_private looks for the secrets themselves afterwards.
PRIVATE_EVENTS = ("jdk.JVMInformation,jdk.InitialSystemProperty,jdk.InitialEnvironmentVariable,jdk.SystemProcess,"
                  "jdk.JavaAgent,jdk.NativeAgent,jdk.StringFlag,jdk.ProcessStart")


def remove_private(out_dir, secrets=None):
    """A password can be part of the launch command or the environment, and the JVM copies both into its own files:
    take them out. secrets = {NAME: value} of the ${NAME} the target file uses: a file that still has one of the values
    is not reported as removed. Returns {file: "removed" | why not} for the files that exist."""
    done = {}
    jfr, clean = out_dir / JFR_FILE, out_dir / ("clean-" + JFR_FILE)
    if jfr.exists():
        try:
            p = subprocess.run([jdk_tool("jfr"), "scrub", "--exclude-events", PRIVATE_EVENTS, str(jfr), str(clean)],
                               capture_output=True, text=True, errors="replace", timeout=300)
            if p.returncode == 0 and clean.exists():
                os.replace(clean, jfr)
                done[JFR_FILE] = "removed"
            else:
                done[JFR_FILE] = "not removed: " + (p.stdout + p.stderr).strip()[-300:]
        except (OSError, subprocess.SubprocessError) as e:
            done[JFR_FILE] = f"not removed: {type(e).__name__}"
    comp = out_dir / COMP_LOG
    if comp.exists():  # its head: <vm_arguments> with the options, the command and the system properties
        part, inside, found = comp.with_name("clean-" + COMP_LOG), False, False
        with open(comp, "rb") as src, open(part, "wb") as dst:
            for line in src:
                if inside and line.startswith(b"</vm_arguments>"):
                    inside = False
                if not inside:
                    dst.write(line)
                if not found and line.startswith(b"<vm_arguments>"):
                    inside = found = True
        if found and not inside:
            os.replace(part, comp)
            done[COMP_LOG] = "removed"
        else:
            part.unlink()
            done[COMP_LOG] = "not removed: no complete <vm_arguments> element"
    for name, how in done.items():
        data = (out_dir / name).read_bytes() if secrets and how == "removed" else b""
        if left := [n for n, v in secrets.items() if v and v.encode() in data] if data else []:
            done[name] = "the text of " + ", ".join(f"${{{n}}}" for n in left) + " is still in it"
    return done


def run_one(argv, out_dir, wait_ready, load, cpus=None, env=None, cwd=None, jfr=True, grace_s=300,
            secrets=None):
    """Start argv (already holding jvm_flags) once, wait_ready(proc), start JFR, load(), stop; returns marks.

    wait_ready(proc) raises if the app does not get ready; load() runs the traffic (may be a no-op).
    secrets: see remove_private."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    marks = {"cmd": argv}
    with open(out_dir / "app.log", "w", encoding="utf-8") as f:
        proc = proc_util.popen(targetfile.expand_all(argv), cpus, stdout=f, stderr=subprocess.STDOUT, env=env, cwd=cwd,
                               **proc_util.spawn_kwargs())
        try:
            wait_ready(proc)
            # the split point: the last class loaded before readiness was seen (no attach has happened yet)
            marks["ready_uptime_s"] = last_uptime(out_dir / CLASS_LOG)
            if jfr:
                jfr_path = (out_dir / JFR_FILE).resolve()
                ok, out = jcmd(proc.pid, "JFR.start", f"name={JFR_NAME}", "settings=profile",
                               f"filename={jfr_path}")
                marks["jfr_start"] = {"ok": ok, "output": out[-500:]}
            load()
            marks["load_end_uptime_s"] = vm_uptime(proc.pid)
            if jfr and marks["jfr_start"]["ok"]:
                ok, out = jcmd(proc.pid, "JFR.stop", f"name={JFR_NAME}")
                marks["jfr_stop"] = {"ok": ok, "output": out[-500:]}
        finally:
            # a clean exit path writes compilation.xml completely (LogCompilation merges its per-thread logs then)
            marks["stop"] = proc_util.stop(proc, grace_s=grace_s)
            marks["private"] = remove_private(out_dir, secrets)
    return marks


# --------------------------------------------------------------------------- reading the output

def phase(t, marks):
    if t is None:
        return "unknown"
    r, e = marks.get("ready_uptime_s"), marks.get("load_end_uptime_s")
    if r is None or t <= r:
        return "until_ready" if r is not None else "unknown"
    if e is None or t <= e:
        return "load"
    return "after_load"


def source_group(source):
    """(kind, key) for a class+load "source:" string, by its literal form only:
    cache = "shared objects file..." (CDS archive or AOT cache), jdk = "jrt:/<module>",
    jar = "file:" or "jar:" URL (key = the innermost jar or folder), other = anything else (key = as reported)."""
    s = source.strip()
    if s.startswith("shared objects file"):
        return "cache", s
    if s.startswith("jrt:/"):
        return "jdk", s
    if s.startswith(("file:", "jar:")):
        inner = s.rstrip("/").rstrip("!").split("!/")[-1].rstrip("/").rstrip("!")
        key = inner.rsplit("/", 1)[-1] if inner.endswith(".jar") else inner.replace("jar:", "").replace("file:", "")
        return "jar", key
    return "other", s


def package_group(name, depth=2):
    parts = name.split(".")[:-1]
    return ".".join(parts[:depth]) if parts else "(default package)"


def class_facts(path, marks):
    counts = {p: Counter() for p in ("until_ready", "load", "after_load", "unknown")}
    by_key = defaultdict(Counter)        # (kind, key) -> phase counts
    by_pkg = defaultdict(Counter)        # package -> {"cache": n, "not_cache": n}
    total = 0
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"present": False}
    for line in lines:
        m = CLASS_RE.match(line)
        if not m:
            continue
        total += 1
        t, name, source = float(m.group(1)), m.group(2), m.group(3)
        kind, key = source_group(source)
        ph = phase(t, marks)
        counts[ph][kind] += 1
        by_key[f"{kind}: {key}"][ph] += 1
        by_pkg[package_group(name)]["cache" if kind == "cache" else "not_cache"] += 1
    return {
        "present": True,
        "total": total,
        "by_phase_and_kind": {p: dict(c) for p, c in counts.items() if c},
        "by_source": {k: dict(v) for k, v in sorted(by_key.items(), key=lambda kv: -sum(kv[1].values()))},
        "by_package": {k: dict(v) for k, v in sorted(by_pkg.items(), key=lambda kv: -sum(kv[1].values()))},
    }


def compilation_facts(path, marks):
    """Counts from a LogCompilation file (only the top-level event lines are read, line by line)."""
    p = Path(path)
    if not p.exists():
        return {"present": False}
    nm = defaultdict(Counter)            # phase -> "compiler level" counts
    buckets = defaultdict(Counter)       # load bucket index -> level counts
    late = defaultdict(list)             # bucket index -> level-4 methods
    not_entrant = defaultdict(Counter)   # phase -> reason
    traps = Counter()                    # "reason / action" of runtime uncommon traps (lines with a thread)
    deopt = Counter()                    # <deoptimized reason=...>
    kinds = Counter()                    # compile_kind (osr, c2n native wrapper, ...)
    r, e = marks.get("ready_uptime_s"), marks.get("load_end_uptime_s")
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("<nmethod "):
                a = dict(ATTR_RE.findall(line))
                t = float(a["stamp"]) if "stamp" in a else None
                ph = phase(t, marks)
                label = f"{a.get('compiler') or '-'} level {a.get('level', '?')}"
                nm[ph][label] += 1
                if a.get("compile_kind"):
                    kinds[a["compile_kind"]] += 1
                if ph == "load" and r is not None:
                    b = int((t - r) // BUCKET_S)
                    buckets[b][f"level {a.get('level', '?')}"] += 1
                    if a.get("level") == "4":
                        late[b].append(a.get("method", "?"))
            elif line.startswith("<make_not_entrant "):
                a = dict(ATTR_RE.findall(line))
                t = float(a["stamp"]) if "stamp" in a else None
                not_entrant[phase(t, marks)][a.get("reason", "?")] += 1
            elif line.startswith("<uncommon_trap thread="):
                a = dict(ATTR_RE.findall(line))
                traps[f"{a.get('reason', '?')} / {a.get('action', '?')}"] += 1
            elif line.startswith("<deoptimized "):
                a = dict(ATTR_RE.findall(line))
                deopt[a.get("reason", "?")] += 1
    last = max(buckets) if buckets else None
    return {
        "present": True,
        "nmethods_by_phase": {k: dict(v) for k, v in nm.items()},
        "compile_kinds": dict(kinds),
        "load_buckets_s": BUCKET_S,
        "load_buckets": [{"from_s": b * BUCKET_S, **dict(buckets[b])} for b in sorted(buckets)],
        "last_bucket_level4_methods": late.get(last, [])[:LATE_METHODS] if last is not None else [],
        "last_bucket_level4_count": len(late.get(last, [])) if last is not None else 0,
        "made_not_entrant": {k: dict(v) for k, v in not_entrant.items()},
        "runtime_uncommon_traps": dict(traps.most_common()),
        "deoptimized": dict(deopt.most_common()),
    }


def aot_lines(path):
    try:
        return [l for l in Path(path).read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    except OSError:
        return None


def jfr_facts(path):
    """Event counts from `jfr summary` (the JDK's own tool); the file stays for `jfr view` / `jfr print`."""
    p = Path(path)
    if not p.exists():
        return {"present": False}
    try:
        r = subprocess.run([jdk_tool("jfr"), "summary", str(p)], capture_output=True, text=True, errors="replace", timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        return {"present": True, "file_mb": round(p.stat().st_size / 1e6, 1), "summary_error": str(e)}
    events = {}
    for line in r.stdout.splitlines():
        m = re.match(r"^\s+([\w.]+)\s+(\d+)\s+\d+\s*$", line)
        if m and int(m.group(2)):
            events[m.group(1)] = int(m.group(2))
    return {"present": True, "file_mb": round(p.stat().st_size / 1e6, 1),
            "events": dict(sorted(events.items(), key=lambda kv: -kv[1]))}


def facts(out_dir, marks):
    d = Path(out_dir)
    return {
        "marks": marks,
        "classes": class_facts(d / CLASS_LOG, marks),
        "cache_log": aot_lines(d / AOT_LOG),
        "jit": compilation_facts(d / COMP_LOG, marks),
        "jfr": jfr_facts(d / JFR_FILE),
    }


# --------------------------------------------------------------------------- report

PHASES = (("until_ready", "until ready"), ("load", "during load"), ("after_load", "after load"),
          ("unknown", "unknown"))
KINDS = ("cache", "jdk", "jar", "other")


def _sum(d):
    return sum(d.values()) if d else 0


def cache_mb(cfg):
    """Size of the config's cache file from manifest cost (lab.config_cost), None if it has none or none recorded."""
    for v in (cfg.get("cost") or {}).values():
        if v.get("kind") in ("aot", "cds", "provided"):
            return v.get("size_mb")
    return None


def config_section(name, f, cfg=None):
    L = [f"## {name}", ""]
    m = f["marks"]
    mb = cache_mb(cfg or {})
    if mb is not None:
        L.append(f"- cache file: {mb:g} MB (build and training times: manifest.json, cost)")
    L.append(f"- stop: {m.get('stop')}; JFR: "
             + ("started after ready" if m.get("jfr_start", {}).get("ok") else
                f"not started ({m.get('jfr_start', {}).get('output', 'disabled')[:200]})"))
    if left := {k: v for k, v in m.get("private", {}).items() if v != "removed"}:
        L.append("- WARNING: these files can still hold a password from the launch command or the environment: "
                 + "; ".join(f"{k} ({v})" for k, v in left.items()))
    c = f["classes"]
    if c.get("present"):
        L += ["", f"### Classes loaded: {c['total']} (source as logged by -Xlog:class+load)", "",
              "| phase | " + " | ".join(KINDS) + " | total |", "|---|" + "---:|" * (len(KINDS) + 1)]
        for ph, label in PHASES:
            row = c["by_phase_and_kind"].get(ph)
            if row:
                L.append(f"| {label} | " + " | ".join(str(row.get(k, 0)) for k in KINDS) + f" | {_sum(row)} |")
        L += ["", "cache = `shared objects file` (CDS archive or AOT cache), jdk = `jrt:/`, jar = a jar or folder "
              "URL, other = any other source string (e.g. classes defined at run time).", ""]
        L += ["| package (2 levels) | from cache | not from cache |", "|---|---:|---:|"]
        for pkg, v in list(c["by_package"].items())[:TOP_GROUPS]:
            L.append(f"| {pkg} | {v.get('cache', 0)} | {v.get('not_cache', 0)} |")
        not_cache = [(k, v) for k, v in c["by_source"].items() if not k.startswith("cache")]
        if not_cache:
            L += ["", "Sources other than the cache (most classes first):", "",
                  "| source | until ready | during load | after load |", "|---|---:|---:|---:|"]
            for k, v in not_cache[:TOP_GROUPS]:
                L.append(f"| {k} | {v.get('until_ready', 0)} | {v.get('load', 0)} | {v.get('after_load', 0)} |")
    else:
        L += ["", "- class load log: missing"]
    if f["cache_log"] is not None:
        L += ["", f"### Cache log (warnings and errors): {len(f['cache_log'])} line(s)", ""]
        L += ["```", *f["cache_log"][:40], "```"] if f["cache_log"] else ["(none)"]
    j = f["jit"]
    if j.get("present"):
        L += ["", "### JIT (LogCompilation)", "", "| compiler level | " + " | ".join(l for _, l in PHASES[:3]) + " |",
              "|---|" + "---:|" * 3]
        labels = sorted({k for v in j["nmethods_by_phase"].values() for k in v})
        for lb in labels:
            L.append(f"| {lb} | " + " | ".join(str(j["nmethods_by_phase"].get(p, {}).get(lb, 0))
                                               for p, _ in PHASES[:3]) + " |")
        if j["load_buckets"]:
            lv = sorted({k for b in j["load_buckets"] for k in b if k != "from_s"})
            L += ["", f"Compilations during load, per {j['load_buckets_s']} s after ready:", "",
                  "| from s | " + " | ".join(lv) + " |", "|---:|" + "---:|" * len(lv)]
            for b in j["load_buckets"]:
                L.append(f"| {b['from_s']} | " + " | ".join(str(b.get(k, 0)) for k in lv) + " |")
            L += ["", f"Level 4 compilations in the last bucket: {j['last_bucket_level4_count']}"
                  + (f" (first {LATE_METHODS} in facts.json)" if j["last_bucket_level4_count"] > LATE_METHODS else "")]
            L += [f"- `{x}`" for x in j["last_bucket_level4_methods"][:10]]
        ne = {p: _sum(v) for p, v in j["made_not_entrant"].items()}
        L += ["", "- made not entrant: " + (", ".join(f"{dict(PHASES)[p]} {n}" for p, n in ne.items()) or "0"),
              "- deoptimized (reason: count): " + (", ".join(f"{k}: {v}" for k, v in j["deoptimized"].items()) or "0"),
              "- runtime uncommon traps (reason / action: count): "
              + (", ".join(f"{k}: {v}" for k, v in list(j["runtime_uncommon_traps"].items())[:10]) or "0")]
    else:
        L += ["", "- compilation log: missing"]
    jf = f["jfr"]
    if jf.get("present"):
        L += ["", f"### JFR ({jf['file_mb']} MB, from ready to load end)", ""]
        if "events" in jf:
            L += [", ".join(f"{k} {v}" for k, v in list(jf["events"].items())[:TOP_GROUPS])]
        else:
            L += [f"jfr summary failed: {jf.get('summary_error')}"]
    L.append("")
    return L


def write_report(session, header_lines):
    session = Path(session)
    manifest = json.loads((session / "manifest.json").read_text(encoding="utf-8"))
    all_facts = {}
    for c in manifest["configs"]:
        p = session / c["name"] / "facts.json"
        if p.exists():
            all_facts[c["name"]] = json.loads(p.read_text(encoding="utf-8"))
    (session / "diag.json").write_text(json.dumps(all_facts, indent=1), encoding="utf-8")
    L = [f"# {session.name} (diagnosis)", "",
         "> Diagnosis run: class loading, cache and JIT logging plus JFR were on. They change timings, so this "
         "report has counts and lists only, no durations. Timings come from `lab.py run`.", "",
         *header_lines, ""]
    if manifest.get("failures"):
        L += [f"> WARNING: {len(manifest['failures'])} failed config(s): " + "; ".join(manifest["failures"]), ""]
    for c in manifest["configs"]:
        if c["name"] in all_facts:
            L += config_section(c["name"], all_facts[c["name"]], c)
        else:
            L += [f"## {c['name']}", "", "(no facts: see failures)", ""]
    L += ["## Commands", ""] + [f"- **{c['name']}**: `{' '.join(c['cmd'])}`" for c in manifest["configs"]]
    L += ["", "Per config: facts.json (everything above, untruncated), class-load.log, compilation.xml, aot.log, "
          "recording.jfr (`jfr view <view> recording.jfr`, `jfr print --events <type> recording.jfr`), app.log. "
          "All configs: diag.json."]
    (session / "report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    return session / "report.md"
