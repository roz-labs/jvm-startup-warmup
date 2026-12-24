"""
Declarative description of everything scripts/lab.py can build and measure.

Edit this file to add a mode or an axis; lab.py itself holds no mode-specific logic.
Everything about the application itself (build, endpoints, database, its own
warm-up switch) is in its target profile: scripts/targets/<name>.py.

A *config* = one mode + one value per axis. Its name is the mode plus every
non-default axis value, e.g. "saot-trained+w300+c1".
"""

# ---------------------------------------------------------------------------
# Modes: how the app is started.
#   jar      which build: "plain" (normal) or "saot" (mvnw -Paot, Spring AOT)
#   layout   "fat" = java -jar bench-app.jar, "ext" = jarmode tools extract layout
#   cache    None | "cds" (AppCDS, trained to onRefresh) | "aot" (JDK 25 AOT cache)
#            | "provided" (an AOT cache made elsewhere, given with --cache: not trained here, checked first)
#   train    for "aot": "refresh" (onRefresh) or "load" (load for <train> seconds, see axis)
#   spring_aot  add -Dspring.aot.enabled=true
# ---------------------------------------------------------------------------
MODES = {
    "plain":        dict(jar="plain", layout="fat"),
    "extracted":    dict(jar="plain", layout="ext"),
    "appcds":       dict(jar="plain", layout="ext", cache="cds"),
    "aot-cache":    dict(jar="plain", layout="ext", cache="aot", train="refresh"),
    "aot-trained":  dict(jar="plain", layout="ext", cache="aot", train="load"),
    "spring-aot":   dict(jar="saot",  layout="fat", spring_aot=True),
    "saot-appcds":  dict(jar="saot",  layout="ext", cache="cds", spring_aot=True),
    "saot-trained": dict(jar="saot",  layout="ext", cache="aot", train="load", spring_aot=True),
    "aot-provided": dict(jar="plain", layout="ext", cache="provided"),
}

# ---------------------------------------------------------------------------
# Axes: independent knobs. "default" values are left out of the config name.
#   jvm(value)  -> extra JVM options
#   target_arg  -> app arguments come from the target profile's axis_args[<key>] (the axis needs
#                  the app's cooperation; a target without that key cannot use the axis)
#   needs       -> the axis only applies to modes with these properties
# ---------------------------------------------------------------------------
AXES = {
    # requests the app sends to itself before it reports ready (the target's own warm-up runner)
    "warmup": dict(default=0, tag="w", cast=int, target_arg="warmup"),
    # JIT: tiered (C1+C2) or C1 only
    "compiler": dict(default="tiered", tag="", cast=str, choices=("tiered", "c1"),
                     jvm=lambda v: ["-XX:TieredStopAtLevel=1"] if v == "c1" else []),
    # JEP 515 method profiles from the AOT cache: on, or ignored at run time (same cache file)
    "profile": dict(default="on", tag="", cast=str, choices=("on", "noprof"), needs=dict(cache="aot"),
                    jvm=lambda v: ["-XX:+UnlockDiagnosticVMOptions", "-XX:-AOTReplayTraining"] if v == "noprof" else []),
    # seconds of load during AOT cache training (modes with train="load")
    "train": dict(default=60, tag="t", cast=int, needs=dict(train="load")),
    # CPUs for the app, in training and in runs (0 = no limit). How depends on the OS and on what the JVM reports
    # (lab.cpu_limit): bound to CPUs (Linux, Windows; the load generator gets the rest), plus
    # -XX:ActiveProcessorCount where a bound JVM still reports more CPUs, or only that flag (macOS).
    "cpus": dict(default=0, tag="cpu", cast=int),
}

# ---------------------------------------------------------------------------
# Measurement settings
# ---------------------------------------------------------------------------
LOAD = dict(duration_s=60, rate=200, concurrency=16)
CLIENT_WARMUP_S = 20            # warm load generator before each run (bench.py --client-warmup-url)
WARM_INSTANCE_WARMUP_S = 60     # load on the warm instance before the session starts
RUN_OVERHEAD_S = 30             # time estimate only: a run's seconds besides its load (client warmup, start, stop)
STARTUP_RUN_S = 10              # time estimate only: a run without load (--duration-s 0; no client to warm)
TRAIN_RATE = 200                # req/s during AOT cache training
# Warm-up done ("settle") = start of the first `window_s` window whose mean p50 is within `tolerance` of the run's
# steady p50 (median p50 from `steady_from_s` to the end). Relative, so it carries over to another DB or host.
# Calibrated on bench-app with Postgres (plain + saot-trained, 3 runs each): steady 5 s windows stayed within 4.5%
# of that median. A fixed threshold in ms does not carry over between databases and hosts.
SETTLE = dict(window_s=5, tolerance=0.05, steady_from_s=20)

# Metrics shown in report.md, in this order: (key, label, format)
METRICS = [
    ("ready_ms", "ready ms", "{:.0f}"),
    ("cold_req_ms", "cold req ms", "{:.1f}"),
    ("warmup_ms", "self-warmup ms", "{:.0f}"),
    ("s0_p99", "s0 p99 ms", "{:.1f}"),
    ("s0_max", "s0 max ms", "{:.1f}"),
    ("p99_s1_5", "p99 s1-5 ms", "{:.1f}"),
    ("settle_s", "settle s", "{:.0f}"),
    ("load_p99", "load p99 ms", "{:.2f}"),
    ("rss_ready_mb", "RSS@ready MB", "{:.0f}"),
    ("rss_peak_mb", "RSS peak MB", "{:.0f}"),
    ("errors", "errors", "{:.0f}"),
]
