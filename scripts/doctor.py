#!/usr/bin/env python3
"""
doctor.py: what is there, read without starting the application.

Three layers, each needs a little more input:

  jar      the jar file alone (zip entries, MANIFEST.MF, class file headers)
  launch   the -XX options of a start command or JAVA_OPTS: does the java on PATH recognize them?
  env      this machine: OS, CPUs, the java on PATH, Docker, cgroup limits

  python3 scripts/doctor.py --jar app.jar
  python3 scripts/doctor.py --jar app.jar --cmd "java -XX:+UseZGC -jar app.jar" --env
  python3 scripts/doctor.py --flags AOTCache,AOTMode            (does java on PATH recognize these -XX flags?)
  python3 scripts/doctor.py --java-opts="$JAVA_OPTS" --env --json --out facts.json   (note the =: the value starts with -)

Output is FACTS ONLY: what was found and where (evidence). It never says what to do:
interpreting the facts and recommending is the agent's job (AI at the leaves), with
current sources. A value the tool could not determine is reported as unknown with
the reason, never guessed.

Python 3.8+, standard library only, no Docker, no database, works on Linux, macOS, Windows.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

SCHEMA = "jvm-startup-warmup/doctor-facts/3"

# class file major version -> Java feature release (major 45 = Java 1.1, 52 = 8, 65 = 21, 69 = 25)
def java_of_major(major):
    return major - 44 if major >= 49 else None


def unknown(reason):
    return {"unknown": reason}


# --------------------------------------------------------------------------- jar layer

def parse_manifest(text):
    """MANIFEST.MF -> dict (continuation lines start with one space)."""
    out, key = {}, None
    for line in text.splitlines():
        if line.startswith(" ") and key:
            out[key] += line[1:]
        elif ":" in line:
            key, _, val = line.partition(":")
            key = key.strip()
            out[key] = val.strip()
    return out


def class_major(data):
    if len(data) < 8 or data[:4] != b"\xca\xfe\xba\xbe":
        return None
    return struct.unpack(">H", data[6:8])[0]


def jar_facts(path):
    p = Path(path)
    if not p.is_file():
        return {"path": str(p), "error": "file not found"}
    f = {"path": str(p.resolve()), "size_bytes": p.stat().st_size}
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    f["sha256"] = h.hexdigest()
    try:
        z = zipfile.ZipFile(p)
    except zipfile.BadZipFile:
        f["error"] = "not a zip/jar file"
        return f
    names = z.namelist()
    mf_text = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace") if "META-INF/MANIFEST.MF" in names else None
    mf = parse_manifest(mf_text) if mf_text else {}
    f["manifest"] = {k: mf[k] for k in ("Main-Class", "Start-Class", "Spring-Boot-Version", "Build-Jdk-Spec", "Java-Version",
                                         "Created-By", "Implementation-Title", "Implementation-Version",
                                         "Spring-Boot-Classes", "Spring-Boot-Lib", "Spring-Boot-Classpath-Index",
                                         "Spring-Boot-Layers-Index", "Multi-Release") if k in mf}
    if not mf_text:
        f["manifest"] = unknown("no META-INF/MANIFEST.MF")

    nested = [n for n in names if n.startswith("BOOT-INF/lib/") and n.endswith(".jar")]
    class_path = mf.get("Class-Path", "").split()
    main = mf.get("Main-Class", "")
    if nested and "BOOT-INF/" in mf.get("Spring-Boot-Classes", "BOOT-INF/"):
        layout, evidence = "spring-boot-fat-jar", f"{len(nested)} jars nested under BOOT-INF/lib/, Main-Class {main}"
        libs = [n.rsplit("/", 1)[1] for n in nested]
        app_prefix = mf.get("Spring-Boot-Classes", "BOOT-INF/classes/")
    elif class_path:
        missing = [c for c in class_path if not (p.parent / c).is_file()]
        layout = "classpath-manifest"
        evidence = (f"Class-Path lists {len(class_path)} jars next to the jar"
                    + (f"; {len(missing)} of them missing on disk" if missing else "; all present on disk"))
        libs = [c.rsplit("/", 1)[-1] for c in class_path]
        f["class_path_missing"] = missing
        app_prefix = ""
    elif "org/springframework/boot/loader/" in "".join(names[:2000]) or "WEB-INF/lib/" in "".join(names[:2000]):
        layout, evidence, libs, app_prefix = "war-or-other-boot-archive", "Spring Boot loader or WEB-INF/ found", [], "WEB-INF/classes/"
    else:
        layout, evidence, libs, app_prefix = "plain-jar", "no nested jars and no Class-Path in the manifest", [], ""
    f["layout"] = {"value": layout, "evidence": evidence}
    f["spring_boot_loader_main"] = main.startswith("org.springframework.boot.loader")
    f["libraries"] = {"count": len(libs), "jars": sorted(libs)}  # names only: what a library is, the agent knows

    app_classes = [n for n in names if n.endswith(".class") and n.startswith(app_prefix)
                   and not n.startswith("org/springframework/boot/loader/") and not n.startswith("META-INF/")]
    f["app_classes"] = len(app_classes)

    # bytecode level: the start class, and the highest major over the application's own classes
    start = mf.get("Start-Class") or (main if not f["spring_boot_loader_main"] else None)
    byte = {}
    if start:
        entry = app_prefix + start.replace(".", "/") + ".class"
        if entry in names:
            major = class_major(z.read(entry)[:8])
            byte["start_class"] = {"class": start, "major": major, "java": java_of_major(major) if major else None}
        else:
            byte["start_class"] = unknown(f"{entry} not in the jar")
    majors = {}
    for n in app_classes:
        m = class_major(z.open(n).read(8))
        if m:
            majors[m] = majors.get(m, 0) + 1
    if majors:
        top = max(majors)
        byte["app_classes_max"] = {"major": top, "java": java_of_major(top), "histogram": {str(k): v for k, v in sorted(majors.items())}}
    f["bytecode"] = byte or unknown("no application classes found")

    # Spring AOT (build-time processing) leaves generated classes and hints in the jar
    gen = {
        "bean_definitions_classes": sum("__BeanDefinitions" in n for n in app_classes),
        "application_context_initializer_classes": sum("__ApplicationContextInitializer" in n for n in app_classes),
        "aot_hint_files": sum(n.startswith(app_prefix + "META-INF/native-image/") for n in names),
    }
    f["spring_aot"] = {"present": gen["bean_definitions_classes"] > 0, **gen,
                       "evidence": "count of generated *__BeanDefinitions / *__ApplicationContextInitializer classes"}
    f["indexes"] = {"classpath_idx": "BOOT-INF/classpath.idx" in names, "layers_idx": "BOOT-INF/layers.idx" in names}
    props = [n for n in names if re.search(r"(^|/)application(-[\w-]+)?\.(properties|ya?ml)$", n)]
    f["config_files"] = props
    return f


# --------------------------------------------------------------------------- launch layer (read_tokens: for cachecheck.py)

def split_cmd(text):
    return shlex.split(text, posix=(os.name != "nt"))


def read_tokens(tokens, is_cmd):
    """-> (jvm options, start target, app args). Two-token module options become --opt=value."""
    jvm, app, target, i = [], [], None, 0
    if is_cmd and tokens and re.search(r"(^|[/\\])java(\.exe)?$", tokens[0]):
        i = 1
    while i < len(tokens):
        tk = tokens[i]
        if is_cmd and tk == "-jar" and i + 1 < len(tokens):
            return jvm, {"kind": "jar", "value": tokens[i + 1]}, tokens[i + 2:]
        if tk in ("-cp", "-classpath", "--class-path", "-p", "--module-path") and i + 1 < len(tokens):
            jvm += [tk, tokens[i + 1]]
            i += 2
            continue
        if tk in ("--add-opens", "--add-exports", "--add-modules", "--add-reads", "--enable-native-access") and i + 1 < len(tokens):
            jvm.append(f"{tk}={tokens[i + 1]}")
            i += 2
            continue
        if is_cmd and not tk.startswith("-"):
            return jvm, {"kind": "main_class", "value": tk}, tokens[i + 1:]
        jvm.append(tk)
        i += 1
    return jvm, target, app


def launch_facts(cmd=None, java_opts=()):
    """Which -XX options of a start command and JAVA_OPTS the java on PATH does not recognize. What the command says is
    not repeated or explained here: whoever gives it can read it."""
    names = {n for text in [*java_opts, *([cmd] if cmd else [])] for n in xx_names(split_cmd(text))}
    q = flag_query(sorted(names)) if names else {}
    return q if "unknown" in q else {"xx_asked": sorted(names),
                                     "xx_not_recognized_by_local_java": [n for n, v in q.items() if not v["recognized"]]}


# --------------------------------------------------------------------------- JVM flags (asked from the JVM itself)

XX_RE = re.compile(r"^-XX:[+-]?([A-Za-z]\w*)(?:=.*)?$")
FLAG_LINE_RE = re.compile(r"^\s*(\w+)\s+(\w+)\s+:?=\s(.*?)\s*\{([^}]*)\}")
FLAGS_PROBE = ["-XX:+UnlockDiagnosticVMOptions", "-XX:+UnlockExperimentalVMOptions", "-XX:+PrintFlagsFinal", "-version"]
_flag_cache = {}


def parse_flags(text):
    """java -XX:+PrintFlagsFinal output -> {name: {"type", "value", "kind"}}."""
    out = {}
    for line in text.splitlines():
        m = FLAG_LINE_RE.match(line)
        if m:
            out[m.group(2)] = {"type": m.group(1), "value": m.group(3).strip(), "kind": m.group(4).strip()}
    return out


def jvm_flags(java="java"):
    """Every -XX flag the given JVM recognizes (product, diagnostic, experimental), or None if it cannot be asked.

    This is how the tools learn what a JDK supports: no table of "feature X since JDK N" is kept here,
    because the JVM's own answer is always current, also for vendor backports and future releases."""
    if java not in _flag_cache:
        rc, out, _ = run([java, *FLAGS_PROBE])
        _flag_cache[java] = parse_flags(out) if rc == 0 else None
    return _flag_cache[java]


def xx_names(options):
    """['-XX:+UseZGC', '-XX:AOTCache=a', '-Xmx1g'] -> ['UseZGC', 'AOTCache'] (only -XX options have names to check)."""
    return [m.group(1) for m in (XX_RE.match(o) for o in options) if m]


def flag_query(names, java="java"):
    known = jvm_flags(java)
    if known is None:
        return unknown(f"could not run: {java} {' '.join(FLAGS_PROBE)}")
    return {n: ({"recognized": True, **known[n]} if n in known else {"recognized": False}) for n in names}


# --------------------------------------------------------------------------- env layer

def run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "", str(e)


def java_facts():
    java = shutil.which("java")
    if not java:
        return unknown("no java on PATH")
    rc, out, err = run(["java", "-XshowSettings:properties", "-version"])
    props = dict(re.findall(r"^\s+(java\.(?:vm\.)?(?:version|vendor|name)|java\.home|os\.arch) = (.*)$", err, re.M))
    version_lines = [l for l in err.splitlines() if not l.startswith(("Picked up", " ", "\t", "Property settings"))]
    feature = None
    if "java.version" in props:
        m = re.match(r"(\d+)(?:\.(\d+))?", props["java.version"])
        feature = int(m.group(1)) if m and m.group(1) != "1" else (int(m.group(2)) if m else None)
    f = {"path": java, "version": props.get("java.version"), "feature": feature, "vendor": props.get("java.vendor"),
         "vm": props.get("java.vm.name"), "vm_version": props.get("java.vm.version"), "home": props.get("java.home"),
         "arch": props.get("os.arch"), "version_text": "\n".join(version_lines[-3:])}
    picked = [l for l in err.splitlines() if l.startswith("Picked up ")]
    if picked:
        f["picked_up_options"] = picked
    rc, out, err = run(["java", "-XshowSettings:system", "-version"])
    sysm = {}
    for line in err.splitlines():
        m = re.match(r"^\s{4}([A-Za-z][\w &]+):\s*(.*)$", line)
        if m and m.group(1) not in ("List of Processors", "List of Effective Processors"):
            sysm[m.group(1).strip()] = m.group(2).strip()
    flags = jvm_flags("java")
    f["xx_flags"] = ({"recognized": len(flags), "probe": "java " + " ".join(FLAGS_PROBE)} if flags is not None
                     else unknown("java -XX:+PrintFlagsFinal failed"))
    f["container_view"] = sysm or unknown("-XshowSettings:system printed no container metrics (not Linux, or no cgroup)")
    return f


def docker_facts():
    out = {}
    for tool in ("docker", "podman", "colima", "nerdctl"):
        out[tool] = {"on_path": bool(shutil.which(tool))}
    if out["docker"]["on_path"]:
        rc, so, se = run(["docker", "info", "--format", "{{.ServerVersion}}|{{.OperatingSystem}}|{{.NCPU}}|{{.MemTotal}}"])
        if rc == 0 and so.strip():
            v, osn, ncpu, mem = (so.strip().split("|") + ["", "", "", ""])[:4]
            out["docker"].update(daemon_reachable=True, server_version=v, server_os=osn, cpus=ncpu, mem_bytes=mem)
        else:
            out["docker"].update(daemon_reachable=False, error=(se or so).strip().splitlines()[-1:] or ["no output"])
    return out


def cgroup_facts():
    if platform.system() != "Linux":
        return unknown(f"cgroups exist only on Linux (this is {platform.system()})")
    root = Path("/sys/fs/cgroup")
    if (root / "cgroup.controllers").exists():
        f = {"version": 2}
        for name in ("cpu.max", "memory.max", "cpu.weight"):
            p = root / name
            if p.exists():
                f[name] = p.read_text().strip()
        return f
    f = {"version": 1 if (root / "cpu").exists() or (root / "cpu,cpuacct").exists() else None}
    for d in ("cpu,cpuacct", "cpu"):
        q = root / d / "cpu.cfs_quota_us"
        if q.exists():
            f["cpu.cfs_quota_us"] = q.read_text().strip()
            f["cpu.cfs_period_us"] = (root / d / "cpu.cfs_period_us").read_text().strip()
            break
    return f


def env_facts():
    f = {"os": platform.system(), "os_release": platform.release(), "platform": platform.platform(),
         "machine": platform.machine(), "cpus": os.cpu_count(), "python": platform.python_version()}
    if hasattr(os, "sched_getaffinity"):
        f["cpus_usable_by_this_process"] = len(os.sched_getaffinity(0))
    f["java_env_options"] = {k: os.environ[k] for k in ("JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "JAVA_OPTS")
                             if k in os.environ}
    f["java"] = java_facts()
    # build tools use JAVA_HOME, the run uses java on PATH: they can be different JDKs (lab.py builds with
    # JAVA_HOME = java.home of the java on PATH, see buildtool.py)
    jh = os.environ.get("JAVA_HOME")
    if jh:
        jbin = str(Path(jh) / "bin" / ("java.exe" if os.name == "nt" else "java"))
        rc, _, err = run([jbin, "-version"])
        f["java_home"] = {"path": jh, "version_text": "\n".join(l for l in err.splitlines() if not l.startswith("Picked up"))
                          if rc == 0 else unknown(f"{jbin} -version failed")}
    else:
        f["java_home"] = unknown("JAVA_HOME is not set")
    import buildtool
    bt = buildtool.facts(project_dir=Path.cwd())  # what lab.py would build a Maven project in this folder with
    f["maven"] = bt["maven"]
    f["build_java_home"] = bt["build_java_home"] or unknown("java.home of the java on PATH not readable")
    rc, out, _ = run(["git", "--version"]) if shutil.which("git") else (None, "", "")
    f["git"] = out.strip() if rc == 0 else unknown("git is not on PATH (lab.py needs a git clone of the sources)")
    f["containers"] = docker_facts()
    f["cgroup"] = cgroup_facts()
    f["cpu_limit_tools"] = {t: bool(shutil.which(t)) for t in ("taskset", "systemd-run", "cpulimit")}
    if platform.system() == "Darwin":
        for k in ("machdep.cpu.brand_string", "hw.memsize", "hw.perflevel0.physicalcpu", "hw.perflevel1.physicalcpu"):
            rc, so, _ = run(["sysctl", "-n", k])
            if rc == 0:
                f[k] = so.strip()
    return f


# --------------------------------------------------------------------------- output

def collect(jar=None, cmd=None, java_opts=(), env=False, flags=(), cache=None, train_cmd=None):
    facts = {"schema": SCHEMA, "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
             "inputs": {"jar": jar, "cmd": cmd, "java_opts": list(java_opts), "env": env, "flags": list(flags),
                        "cache": cache, "train_cmd": train_cmd}}
    if jar:
        facts["jar"] = jar_facts(jar)
    if cmd or java_opts:
        facts["launch"] = launch_facts(cmd, java_opts)
    if env:
        facts["env"] = env_facts()
    if flags:
        facts["flag_query"] = flag_query(flags)
    if cache:  # the only part that starts a JVM with the app's options; it exits before the app's main method
        import cachecheck
        facts["cache"] = cachecheck.cache_facts(cache, cmd, java_opts, train_cmd)
    return facts


def human(facts):
    """Short readable summary of the same facts (the JSON is the full record)."""
    L = []
    j = facts.get("jar")
    if j:
        L.append(f"jar  {j['path']}")
        if "error" in j:
            L.append(f"     ERROR: {j['error']}")
        else:
            mf = j["manifest"] if "unknown" not in j["manifest"] else {}
            start = mf.get("Start-Class") or ("-" if j["spring_boot_loader_main"] else mf.get("Main-Class", "-"))
            L.append(f"     Spring Boot {mf.get('Spring-Boot-Version', '-')}, start class {start}, "
                     f"built with JDK {mf.get('Build-Jdk-Spec', '-')}")
            L.append(f"     layout: {j['layout']['value']} ({j['layout']['evidence']})")
            b = j["bytecode"]
            if "app_classes_max" in b:
                L.append(f"     bytecode: Java {b['app_classes_max']['java']} (max over {j['app_classes']} application classes)")
            s = j["spring_aot"]
            L.append(f"     Spring AOT classes: {s['bean_definitions_classes']} __BeanDefinitions, "
                     f"{s['application_context_initializer_classes']} __ApplicationContextInitializer")
            libs = j["libraries"]
            L.append(f"     libraries: {libs['count']} jars" + (": " + ", ".join(libs["jars"]) if libs["jars"] else ""))
    la = facts.get("launch")
    if la:
        if "unknown" in la:
            L.append(f"launch: unknown ({la['unknown']})")
        else:
            L.append(f"launch: {len(la['xx_asked'])} -XX options asked, not recognized by java on PATH: "
                     + (", ".join(la["xx_not_recognized_by_local_java"]) or "none"))
    e = facts.get("env")
    if e:
        jv = e["java"]
        L.append(f"env  {e['os']} {e['machine']}, {e['cpus']} cpus, python {e['python']}")
        L.append(f"     java: {jv.get('version', '-')} {jv.get('vendor', '')} ({jv.get('vm', '')})" if "unknown" not in jv
                 else f"     java: unknown ({jv['unknown']})")
        if "unknown" not in jv and isinstance(jv.get("container_view"), dict):
            cv = jv["container_view"]
            L.append(f"     JVM container view: provider {cv.get('Provider', '-')}, effective CPUs {cv.get('Effective CPU Count', '-')}, "
                     f"memory limit {cv.get('Memory Limit', '-')}")
        g = e.get("git")
        if g is not None:
            L.append(f"     git: {g if isinstance(g, str) else 'unknown (' + g['unknown'] + ')'}")
        d = e["containers"]["docker"]
        L.append("     docker: " + ("not on PATH" if not d["on_path"] else
                                    (f"daemon {d['server_version']} ({d['cpus']} cpus)" if d.get("daemon_reachable") else "on PATH, daemon not reachable")))
        cg = e["cgroup"]
        L.append(f"     cgroup: {cg if 'unknown' not in cg else 'none (' + cg['unknown'] + ')'}")
        if "unknown" not in jv:
            xf = jv["xx_flags"]
            L.append(f"     -XX flags recognized by this JVM: {xf.get('recognized', xf.get('unknown'))}")
        jh = e["java_home"]
        if "unknown" not in jh:
            first = jh["version_text"].splitlines()[0] if isinstance(jh["version_text"], str) and jh["version_text"] else "?"
            L.append(f"     JAVA_HOME of this shell: {jh['path']} -> {first}")
        bh = e.get("build_java_home")
        if bh is not None:
            L.append(f"     lab.py builds with JAVA_HOME: {bh if isinstance(bh, str) else 'unknown (' + bh['unknown'] + ')'}"
                     " (java.home of the java on PATH)")
        mv = e.get("maven")
        if mv is not None:
            L.append("     maven: " + (f"{mv.get('version', '?')} ({mv['how']}: {mv['path']})" if "path" in mv and "version" in mv
                                       else mv.get("error", "?")))
        if e["java_env_options"]:
            L.append(f"     java options from environment: {', '.join(e['java_env_options'])}")
    fq = facts.get("flag_query")
    if fq:
        if "unknown" in fq:
            L.append(f"flags: unknown ({fq['unknown']})")
        for n, v in ({} if "unknown" in fq else fq).items():
            dflt = v.get("value") or "''"
            L.append(f"flag {n}: " + (f"recognized ({v['type']}, default {dflt}, {v['kind']})" if v["recognized"]
                                      else "NOT recognized by java on PATH"))
    if facts.get("cache"):
        import cachecheck
        L += cachecheck.human(facts["cache"])
    L.append("(facts only; the full record is the JSON: --json / --out)")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jar", help="jar to read (fat jar, or the jar of an extracted layout)")
    ap.add_argument("--cmd", help="the whole start command, e.g. \"java -XX:+UseZGC -jar app.jar\"")
    ap.add_argument("--java-opts", action="append", default=[], help="JVM options as the start script adds them; write --java-opts=\"...\" (repeatable)")
    ap.add_argument("--env", action="store_true", help="also read this machine: OS, CPUs, java on PATH, Docker, cgroup")
    ap.add_argument("--flags", help="comma list of -XX flag names: does java on PATH recognize them? e.g. AOTCache,AOTMode")
    ap.add_argument("--cache", help="CDS archive (.jsa) or AOT cache: ask the JVM whether --cmd can use it "
                                    "(-XX:+PrintSharedArchiveAndExit; the app's main method does not run)")
    ap.add_argument("--train-cmd", help="the command the cache was trained with: its JVM options are listed next to --cmd's")
    ap.add_argument("--json", action="store_true", help="print the JSON instead of the summary")
    ap.add_argument("--out", help="also write the JSON here (e.g. facts.json)")
    a = ap.parse_args(argv)
    if not (a.jar or a.cmd or a.java_opts or a.env or a.flags):
        ap.error("give at least one of --jar, --cmd, --java-opts, --env, --flags")
    if (a.cache or a.train_cmd) and not a.cmd:
        ap.error("--cache / --train-cmd need --cmd (the start command the cache is meant for)")
    flags = [x.strip().lstrip("-").split(":")[-1].lstrip("+-").split("=")[0] for x in (a.flags or "").split(",") if x.strip()]
    facts = collect(a.jar, a.cmd, a.java_opts, a.env, flags, a.cache, a.train_cmd)
    text = json.dumps(facts, indent=2, ensure_ascii=False)
    if a.out:
        Path(a.out).write_text(text + "\n", encoding="utf-8")
    print(text if a.json else human(facts))
    return 1 if facts.get("jar", {}).get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
