"""
The summary of a measured session: the first section of report.md, and what `lab.py run` and `lab.py report` print.

It holds what a reader needs before the details: the medians, where the start time goes as far as it was measured,
what each config consists of, whether the JVM accepted its cache, and what the session did not measure. Facts from
the session folder only (manifest.json, run.json); nothing is measured or judged here.
"""
import json
import statistics as st

PHASES = [  # (key, label) from the application's own "Started ... in X seconds (process running for Y)" log line
    ("before_spring_ms", "before Spring Boot ms"),
    ("spring_ms", "Spring Boot start ms"),
]
STARTUP = [("ready_ms", "ready ms", "{:.0f}")]
FIRST = [("cold_req_ms", "first request ms", "{:.1f}")]
LOADED = [("s0_p99", "p99 in the first second of load ms", "{:.1f}"), ("load_p99", "p99 of the whole load ms", "{:.2f}"),
          ("settle_s", "warm after s", "{:.0f}")]
MEMORY = [("rss_ready_mb", "memory when ready MB", "{:.0f}")]


def phases(run):
    """Start phases of one run.json, None where the application did not log them (not Spring Boot, or its startup
    log line is off)."""
    total, spring = run.get("process_running_s"), run.get("spring_started_s")
    if total is None or spring is None:
        return dict.fromkeys(k for k, _ in PHASES)
    return {"before_spring_ms": (total - spring) * 1000, "spring_ms": spring * 1000}


def phase_medians(session):
    """{config: {phase: (median, min, max)}} over the session's ok runs."""
    by = {}
    for meta in sorted(session.glob("*/run-*/lab.json")):
        info = json.loads(meta.read_text(encoding="utf-8"))
        if info.get("status") == "ok":
            run = json.loads((meta.parent / "run.json").read_text(encoding="utf-8"))
            by.setdefault(info["config"], []).append(phases(run))
    out = {}
    for name, runs in by.items():
        out[name] = {}
        for key, _ in PHASES:
            vals = [r[key] for r in runs if r[key] is not None]
            if vals:
                out[name][key] = (st.median(vals), min(vals), max(vals))
    return out


def headers_text(headers):
    """Names and where the values come from, never a value."""
    return ", ".join(f"{k} (from the environment: {', '.join(names)})" if names else f"{k} (value in the target file)"
                     for k, names in headers.items())


def answers(session):
    """{config: {"HTTP 200": requests, ...}} of the load, summed over the ok runs (sessions that recorded it)."""
    out = {}
    for meta in sorted(session.glob("*/run-*/lab.json")):
        info = json.loads(meta.read_text(encoding="utf-8"))
        if info.get("status") == "ok":
            run = json.loads((meta.parent / "run.json").read_text(encoding="utf-8"))
            for k, n in ((run.get("load") or {}).get("answers") or {}).items():
                c = out.setdefault(info["config"], {})
                c[k] = c.get(k, 0) + n
    return out


def answers_text(by_status):
    return ", ".join(f"{k}: {n}" for k, n in sorted(by_status.items()))


def cell(value, fmt):
    if value is None:
        return "–"
    v, lo, hi = (fmt.format(x) for x in value)
    return v if lo == hi else f"{v} ({lo}–{hi})"


def table(order, med, phase, loaded):
    cols = STARTUP + [(k, label, "{:.0f}") for k, label in PHASES if any(k in p for p in phase.values())]
    cols += FIRST + (LOADED if loaded else []) + MEMORY
    L = ["| config | runs | " + " | ".join(label for _, label, _ in cols) + " |",
         "|---|---:|" + "---:|" * len(cols)]
    for name in order:
        values = {**med.get(name, {}), **phase.get(name, {})}
        L.append(f"| {name} | {values.get('n', 0)} | "
                 + " | ".join(cell(values.get(key), fmt) for key, _, fmt in cols) + " |")
    return L


def parts(config, modes):
    """What a config consists of besides `java -jar` of the normal build, from the mode table and its axes."""
    mode, axes = modes.get(config.get("mode")), config.get("axes") or {}
    if mode is None:
        return None
    out = []
    if mode["jar"] == "saot":
        out.append("Spring AOT build")
    extracted = "the extracted jar (libraries as separate files)"
    cache = {None: None, "cds": "AppCDS archive, trained by a start without requests",
             "provided": "AOT cache made elsewhere (--cache)",
             "aot": "AOT cache, trained by a start without requests" if mode.get("train") == "refresh"
                    else f"AOT cache, trained with {axes.get('train')} s of load"}[mode.get("cache")]
    if cache:  # one thing, not two: the extracted jar is the form a cache is meant to be used with
        out.append(cache + (f", used with {extracted}" if mode["layout"] == "ext" else ""))
    elif mode["layout"] == "ext":
        out.append(extracted[4:])
    if axes.get("warmup"):
        out.append(f"{axes['warmup']} requests to itself before it reports ready")
    if axes.get("compiler", "tiered") != "tiered":
        out.append("C1 compiler only")
    if axes.get("profile", "on") != "on":
        out.append("method profiles of the cache ignored")
    if axes.get("cpus"):
        out.append(f"{axes['cpus']} CPUs")
    return out


def cache_text(config):
    """The JVM's answer about the config's cache, None for a config without one."""
    cost = config.get("cost") or {}
    cache = next((v for v in cost.values() if v.get("kind") in ("aot", "cds", "provided")), None)
    if not cache:
        return None
    check = cache.get("jvm_check")
    answer = (f"the JVM accepted the cache in a start with {check['option']} before the runs" if check
              else "whether the JVM accepted the cache was not recorded")
    size = [f"{cache['size_mb']:g} MB"] if cache.get("size_mb") is not None else []
    train = [f"trained in {cache['build_s']:g} s"] if cache.get("build_s") is not None else []
    load = cache.get("train_load") or {}
    if load.get("errors"):
        train.append(f"{load['errors']} of {load['requests']} training requests failed: {answers_text(load['answers'])}")
    return answer + (f" ({', '.join(size + train)})" if size or train else "")


def config_lines(configs, modes):
    L = []
    for c in configs:
        p = parts(c, modes)
        m = modes.get(c.get("mode")) or {}
        base = ["`java -jar` of the normal build"] if (m.get("jar"), m.get("layout")) == ("plain", "fat") else []
        what = "not recorded" if p is None else "; ".join(base + p)
        cache = cache_text(c)
        L.append(f"- `{c['name']}`: {what}." + (f" {cache[0].upper() + cache[1:]}." if cache else ""))
    return L


def machine(manifest):
    host = manifest["host"]
    java = next((x for x in manifest["java"].splitlines() if not x.startswith("Picked up")), "JDK not recorded")
    return f"{host.get('machdep.cpu.brand_string', host['machine'])} with {host['cpus']} CPUs, {java}"


def not_measured(loaded, has_phases=True, configs=1):
    """What a measured session of that many configs leaves open; before it runs (plan.py), has_phases is not known yet."""
    L = ["- anything outside the JVM process on the measuring machine: for a pod, image pull, scheduling, probes, restarts and "
         "CPU limits",
         "- which part of the Spring Boot start takes the time" if has_phases else
         "- what the time until ready is spent on: the application logged no Spring Boot start time",
         "- which part of the first request takes the time"]
    if configs > 1:
        L.append("- why one config is faster or slower than another: whole configs are compared, not the parts of one")
    if not loaded:
        L.append("- requests under load and the time until the application is warm (--duration-s 0)")
    return L


def lines(session, manifest, med, modes, warnings=(), hypotheses=()):
    order = [c["name"] for c in manifest["configs"]]
    loaded = manifest["settings"]["duration_s"] > 0
    phase = phase_medians(session)
    has_phases = any(phase.values())
    L = ["## Summary", "", f"Session {session.name}, measured on {machine(manifest)}. Medians (min–max) of the runs:", ""]
    L += table(order, med, phase, loaded)
    L += ["", "ready = from launch until the readiness URL answers 200."
          + (" The two Spring Boot columns come from the application's own \"Started\" log line." if has_phases else "")
          + (" The rule behind \"warm after\" is under Session (settle)." if loaded else "")]
    got = answers(session)
    if got:
        L += ["", "Answers to the load, all runs: " + "; ".join(f"`{n}` {answers_text(got[n])}" for n in order if n in got)
              + "."]
    if warnings:
        L += [""] + list(warnings)
    L += ["", "What each config is:", ""] + config_lines(manifest["configs"], modes)
    if hypotheses:
        L += ["", "Hypotheses:", ""] + list(hypotheses)
    L += ["", "Not measured:", ""] + not_measured(loaded, has_phases, len(order))
    L += ["", "The application's own log of each run is `<config>/run-N/app.log` in the session folder. Lines with a time can "
              "show how long a step took that is not measured here, but not why it took that long."]
    return L
