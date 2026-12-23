"""
Cache check (lab.py doctor --cache): what the JVM says about a CDS archive or AOT cache for a given start command,
without starting the application.

The JVM is asked, not modelled: `java <run options> -XX:AOTCache=<file> -XX:+PrintSharedArchiveAndExit -jar app.jar`
validates the cache against this JVM, these options and this classpath, prints what it checked and exits before the
application's main method runs (no database, no config server). Facts read from that output:

  verdict          "valid" | "invalid" | "rejected" (the JVM did not start with the cache) | unknown
  reasons          the JVM's own warning/error lines about the cache, verbatim
  classpath        what the cache recorded, what the JVM checked now (per entry: result, mtime, size)
  contents         classes per loader, training data entries by kind, archive version, VM version line

With the training command (--train-cmd) the JVM options of training and run are listed side by side
(only in training / only in run). Which difference matters is not decided here: the JVM's verdict above is
the fact, the agent interprets the rest (a cache records no readable copy of its training options).
"""
import datetime as dt
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

import doctor

# options that select, write or verify a cache: replaced by the check's own, listed separately in the diff
CACHE_OPTS = re.compile(r"^-XX:(AOTCache|AOTCacheOutput|AOTConfiguration|AOTMode|SharedArchiveFile|ArchiveClassesAtExit)"
                        r"(=|$)|^-Xshare:|^-XX:[+-](AutoCreateSharedArchive|PrintSharedArchiveAndExit)$")
LEVEL_RE = re.compile(r"^\[[^\]]*\]\[(warning|error)\s*\]")
CP_RECORDED = re.compile(r"\]\s*\((boot|app|module|platform)\s*\)\s*\[(\d+)\]\s*=\s*(.+)$")
CP_CHECK = re.compile(r"\] Checking \[(\d+)\] '([^']+)'(.*)$")
CLASS_LINE = re.compile(r"^\s*\d+: (\S+) (\S+_loader|\S+)$")
TD_LINE = re.compile(r"^\s*\d+: 0x[0-9a-fA-F]+ ([A-Z]) ")
SECTIONS = ("Shared Dictionary", "Shared Builtin Dictionary", "Shared Unregistered Dictionary",
            "Archived TrainingData Dictionary")


def options_of(cmd, java_opts=(), argv=None):
    """(java executable, JVM options, start target) of a start command (a string, or argv as a list), as doctor
    reads it."""
    jvm = []
    for o in java_opts:
        jvm += doctor.read_tokens(doctor.split_cmd(o), is_cmd=False)[0]
    tokens = list(argv) if argv is not None else (doctor.split_cmd(cmd) if cmd else [])
    java = tokens[0] if tokens and re.search(r"(^|[/\\])java(\.exe)?$", tokens[0]) else "java"
    more, target, _ = doctor.read_tokens(tokens, is_cmd=True)
    return java, jvm + more, target


def _argv_options(jvm):
    """doctor joins two-token module options as --opt=value; java accepts that form too."""
    return list(jvm)


def check_argv(cache, cmd, java_opts=(), argv=None):
    java, jvm, target = options_of(cmd, java_opts, argv)
    if not target:
        return None, "no -jar or main class in --cmd: the JVM needs the start target to check the classpath"
    flag = "-XX:SharedArchiveFile=" if str(cache).endswith(".jsa") else "-XX:AOTCache="
    run = [o for o in _argv_options(jvm) if not CACHE_OPTS.match(o)]
    tail = ["-jar", target["value"]] if target["kind"] == "jar" else [target["value"]]
    return [java, *run, flag + str(cache), "-XX:+PrintSharedArchiveAndExit", *tail], None


def parse(text):
    """Facts from the JVM's PrintSharedArchiveAndExit output (any JDK that prints these lines)."""
    lines = text.splitlines()
    out = {"verdict": "unknown", "reasons": [], "recorded_classpath": [], "checked": [],
           "contents": {}, "vm_version": None, "archive_version": None}
    if any(l.strip() == "archive is valid" for l in lines):
        out["verdict"] = "valid"
    elif any(l.strip() == "archive is invalid" for l in lines):
        out["verdict"] = "invalid"
    elif any("Error occurred during initialization of VM" in l for l in lines):
        out["verdict"] = "rejected"
    sec, loaders, td, td_c = None, Counter(), Counter(), 0
    for i, l in enumerate(lines):
        s = l.strip()
        if s in SECTIONS:
            sec = s
            continue
        if LEVEL_RE.match(l) or (l.startswith("[") and re.match(r"^\[\s*\]", l)) \
                or s in ("Error occurred during initialization of VM", "Unable to use AOT cache.",
                         "Unable to use shared archive."):
            out["reasons"].append(s)
            continue
        m = CP_RECORDED.search(l)
        if m and "Reading classpath" not in l:
            out["recorded_classpath"].append({"loader": m.group(1), "index": int(m.group(2)), "path": m.group(3).strip()})
            continue
        m = CP_CHECK.search(l)
        if m:
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            res = "ok" if nxt.rstrip().endswith("] ok") else ("failed: " + nxt.split("] ", 1)[-1].strip() if nxt else "?")
            out["checked"].append({"index": int(m.group(1)), "path": m.group(2), "note": (re.search(r"\((.*)\)", m.group(3)) or [None, None])[1],
                                   "result": res})
            continue
        if "classpath validation:" in l:
            k, v = l.split("] ", 1)[-1].split(":", 1)
            out.setdefault("validation", {})[k.strip()] = v.strip()
        if s.startswith("VM version:"):
            out["vm_version"] = s.split(":", 1)[1].strip()
        if s.startswith("Static archive version"):
            out["archive_version"] = s.rsplit(" ", 1)[-1]
        if sec == "Archived TrainingData Dictionary":
            m = TD_LINE.match(l)
            if m:
                td[m.group(1)] += 1
            elif l.startswith("  C "):
                td_c += 1
        elif sec:
            m = CLASS_LINE.match(l)
            if m:
                loaders[f"{sec}: {m.group(2)}"] += 1
    out["contents"] = {"classes": dict(loaders), "training_data": {**dict(td), **({"C": td_c} if td_c else {})}}
    return out


def file_facts(path):
    p = Path(path)
    if not p.exists():
        return {"exists": False}
    st = p.stat()
    return {"exists": True, "size": st.st_size,
            "mtime": dt.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")}


def option_diff(train_cmd, run_cmd, java_opts=()):
    """JVM options of the training and the run command side by side (cache options listed apart)."""
    _, t, _ = options_of(train_cmd)
    _, r, _ = options_of(run_cmd, java_opts)
    tc, rc = [o for o in t if CACHE_OPTS.match(o)], [o for o in r if CACHE_OPTS.match(o)]
    t, r = [o for o in t if not CACHE_OPTS.match(o)], [o for o in r if not CACHE_OPTS.match(o)]
    return {"only_in_training": [o for o in t if o not in r], "only_in_run": [o for o in r if o not in t],
            "in_both": len([o for o in t if o in r]), "order_differs": [o for o in t if o in r] != [o for o in r if o in t],
            "cache_options": {"training": tc, "run": rc}}


def cache_facts(cache, cmd, java_opts=(), train_cmd=None, timeout=300, argv=None, cwd=None, env=None,
                expand=list):
    """cmd: the start command as text (doctor --cmd), or argv: as a list (lab.py); cwd/env: where and how it runs.
    expand: fills in the values the command names (lab.py: ${NAME}); only the started process gets them."""
    f = {"cache": {"path": str(cache), **file_facts(cache)}}
    run_argv = argv
    argv, err = check_argv(cache, cmd, java_opts, run_argv)
    if err:
        f["check"] = doctor.unknown(err)
    elif not f["cache"]["exists"]:
        f["check"] = doctor.unknown("cache file not found")
    else:
        try:
            p = subprocess.run(expand(argv), capture_output=True, text=True, errors="replace", timeout=timeout,
                               env=env or dict(os.environ), cwd=cwd)
            text = "\n".join(l for l in (p.stdout + "\n" + p.stderr).splitlines() if not l.startswith("Picked up "))
            f["check"] = {"argv": argv, "exit_code": p.returncode, **parse(text)}
            for c in f["check"]["checked"]:
                c.update(file_facts(Path(cwd or ".") / c["path"]))
        except subprocess.TimeoutExpired:  # its text holds the whole command
            f["check"] = doctor.unknown(f"could not run the JVM: no answer within {timeout} s")
        except (OSError, subprocess.SubprocessError) as e:
            f["check"] = doctor.unknown(f"could not run the JVM: {e}")
    if train_cmd and cmd:
        f["option_diff"] = option_diff(train_cmd, cmd, java_opts)
    return f


def human(f):
    L = [f"cache {f['cache']['path']}" + (f" ({f['cache']['size'] / 1e6:.1f} MB, mtime {f['cache']['mtime']})"
                                         if f["cache"].get("exists") else " (not found)")]
    c = f["check"]
    if "unknown" in c:
        L.append(f"     check: unknown ({c['unknown']})")
    else:
        L.append(f"     JVM verdict: {c['verdict']} (exit {c['exit_code']}), VM: {c['vm_version'] or '-'}")
        L += [f"     JVM: {r}" for r in c["reasons"][:12]]
        failed = [x for x in c["checked"] if x["result"] != "ok"]
        L.append(f"     classpath: {len(c['recorded_classpath'])} recorded, {len(c['checked'])} checked, "
                 f"{len(failed)} not ok" + (f"; validation {c['validation']}" if c.get("validation") else ""))
        for x in failed[:5]:
            L.append(f"       [{x['index']}] {x['path']}: {x['result']} (mtime {x.get('mtime', '-')})")
        ct = c["contents"]
        if ct.get("classes"):
            L.append(f"     classes in cache: {ct['classes']}")
        if ct.get("training_data"):
            L.append(f"     training data entries: {ct['training_data']}")
    d = f.get("option_diff")
    if d:
        L.append(f"     options only in training: {d['only_in_training'] or 'none'}")
        L.append(f"     options only in run: {d['only_in_run'] or 'none'}")
        L.append(f"     cache options: training {d['cache_options']['training']}, run {d['cache_options']['run']}")
    return L
