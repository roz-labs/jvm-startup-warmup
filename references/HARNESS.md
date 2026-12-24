# How the harness works

Reference for `scripts/lab.py` and the scripts it uses: what is built, how it is measured, what each file holds and
what is recorded as a fact. Every option is explained by `python3 scripts/<script> --help`. Paths are relative to the
skill's folder.

Contents: Files, Requirements, Build JDK, Sessions, Failed runs, Generated files and parallel sessions, Measurements,
Your own project, CPU count, Diagnosis run, Run kind and cost, Running with a given cache, Windows, Limitations, Tests.

## Files

| Path | Contents |
|---|---|
| `scripts/lab.py` | The measurement harness: builds/trains the modes, manages the database, runs sessions in rotating order, writes `report.md` (settings in `scripts/lab_config.py`) |
| `scripts/doctor.py` | Reads facts without running the app: inside the jar, the launch command, the machine (`lab.py doctor`); with `--cache` asks the JVM whether a cache can be used with a command (`scripts/cachecheck.py`). Facts only, no advice. [DOCTOR.md](DOCTOR.md) |
| `scripts/diagnose.py` | Diagnosis run (`lab.py diagnose`): counts from class loading, the cache log, JIT and JFR; no durations |
| `scripts/targets/` | Target profiles: everything `lab.py` knows about the application it measures. Default `bench_app.py` |
| `scripts/targetfile.py` | `lab-target.json`: makes a team's own application a `lab.py` target (example: `examples/spring-petclinic/`) |
| `scripts/labdb.py` | The lab database for bench-app: Postgres (container) or an H2 server; runs SQL through the app's own JDBC driver (`scripts/java/DbTool.java`, no psql needed) |
| `scripts/proc.py` | OS-specific work: stopping processes, memory, loadavg, power/sleep. Linux, macOS and Windows |
| `scripts/bench.py` | Starts the application; measures startup, the first request, the warmup curve and RSS (used by `lab.py`) |
| `scripts/startup-steps.py` | Slowest Spring startup steps of an app running with `-Dbench.startup-trace=true` |
| `assets/bench-app/` | Sample Spring Boot 4.2 application for learning (Web MVC + JDBC `JdbcClient` + validation + actuator + cache). [README](../assets/bench-app/README.md) |
| `assets/loadgen/LoadGen.java` | Dependency-free HTTP load generator (fixed rate, open loop, per-second p50/p90/p99/max), run from source |

## Requirements

| | Version | Note |
|---|---|---|
| Python | 3.8+ (standard library only) | |
| Git | Any | The skill folder (and a service using `lab-target.json` with a build) must be a git clone: the source fingerprint comes from git. A downloaded ZIP or a folder copied without `.git` stops with that reason |
| JDK | The `java` on PATH; bench-app needs 17+ | bench-app is compiled for that JDK. Which modes it supports is asked from the JVM: `lab.py` stops on `-XX` options it does not recognize, or with `--skip-unsupported` leaves those configs out and lists them in the report |
| Build | Maven: `--maven <path>`, else `mvn` on PATH, else the wrapper `assets/bench-app/mvnw` | The wrapper downloads Maven 3.9.11 on first use; an installed Maven uses your own `settings.xml` (company mirror, proxy) |
| Docker | Optional | Without it, bench-app uses an H2 server |

The repository contains source code only, no built binaries: bench-app is built on your machine.

## Build JDK

Maven and Gradle compile with `JAVA_HOME`; `lab.py` measures with the `java` on PATH. `lab.py`
builds with `JAVA_HOME` set to the `java.home` of the `java` on PATH, so a jar is compiled by the JDK it is measured on
(the log says so when the shell's `JAVA_HOME` differs). The Maven used (version, how it was picked, path) is in the log,
in `manifest.json` -> `build_tool` and in `doctor --env`; its version is part of the jar's fingerprint, so another Maven
version builds the jar again. `LAB_MVN_ARGS` (e.g. `-o`) is appended to every Maven build.

## Sessions

`lab.py` prepares everything itself, including the database: if Docker answers, Postgres in a container; otherwise
an H2 server in a separate JVM (no Docker needed). The choice is made once per copy of this folder and
saved in `assets/bench-app/target/lab/db/choice.json`; `--db postgres|h2` changes it. The report says which database was
used; sessions measured with different databases are not comparable.

```bash
python3 scripts/lab.py doctor --env                            # facts about this machine
python3 scripts/lab.py list                                    # modes, axes, ready artifacts
python3 scripts/lab.py run --mode plain,saot-trained --runs 3 --label first \
  --expect "saot-trained vs plain: ready_ms <= -50%"           # results/lab/<time>-first/report.md
```

A session folder holds `report.md`, `runs.csv` (one row per run), `curves.csv` (per config and second since the load
started: the median across runs of `p50_ms`, `p99_ms`, `rss_mb`, and `runs` = how many runs have that second),
`manifest.json` and the raw data per run. `lab.py report <session>` writes all three files again.

`report.md` starts with a summary; `run` and `report` print it: the medians, the start time split at the application's
own Spring Boot "Started" log line, what each config consists of besides `java -jar`, whether the JVM accepted the
cache in the start before the runs, and what the session did not measure.

`run` and `diagnose` with `--dry-run` print the plan of a session and build or run nothing: what would run, how long each
step takes (the estimate for the starts, the time a step took when it was last done here, or "not known"), what is
written where, what would stop the session, and what it would not measure.

With `--duration-s 0` a run is the startup and the first request only: no load, no `warmup.csv` and no `curves.csv`.

## Failed runs

- **One failed run** does not end the session. The report lists it with its reason and uses the runs that succeeded.
- **Nothing works:** if every config failed in both of the first two rounds, the other rounds are not started. One failed
  start can be chance, so every config gets a second try first.
- **A run was measured but its results cannot be read:** the session stops, because the application is not the cause.
  The raw data is kept, and `lab.py report <session>` reads it once the cause is fixed.
- In all three cases `lab.py` ends with exit status 2, so that a script or an agent does not take the session for a
  good one. `diagnose` lists failed starts the same way.

## Generated files and parallel sessions

- **One session at a time per machine (and user):** `build`, `run` and `diagnose` take an OS file lock
  (`<temp dir>/jvm-startup-warmup/lab.lock`; `LAB_LOCK_DIR` moves it). A second session stops at once and prints the
  running one's pid, command, target, folder and session folder. The OS drops the lock when the process ends in any
  way (also `kill -9` or a crash), so no stale lock is left. `--dry-run`, `list`, `report` and `doctor` take no lock.
- **A reused cache the JVM rejects** (for example after the skill folder was copied without keeping file times, which
  the cache records for every jar) is built again once; the log shows the JVM's reason. A cache given with `--cache`
  is not rebuilt: the session stops with the reason.
- **Stamps:** an artifact's `*.stamp.json` is deleted before it is built and written only when the build finished, so
  an interrupted build is built again next time.
- **Caches are trained into `<cache>.<pid>.part`** and renamed when complete. A training JVM left running by a killed
  session (`kill -9` does not reach `lab.py`'s children) writes, when it exits, only into its own part file, never over a
  newer cache. The training load record (`<cache>.train.csv`) is written the same way. Old part files are removed
  at the next training of that cache.
- **`--allow-dirty`:** the source fingerprint includes uncommitted changes (`git diff HEAD`) and, for every untracked
  file (`git status -uall`), its path, size and mtime: editing an untracked file rebuilds the jar. Files listed in
  `.gitignore` are not part of the fingerprint.

## Measurements (`scripts/bench.py`)

The command after `--` runs as given, so every startup mode (plain JVM, AppCDS, Spring AOT, Leyden AOT cache,
CRaC restore, native image ...) is measured by the same script. The command must use the `PORT` environment variable.

| Metric | Definition |
|---|---|
| `port_open_ms` | from starting the command to the first HTTP answer (external clock) |
| `first_ok_ms` | the first business request returning `200` (`--probe-path`); sent after readiness returns `200`, the moment traffic would be routed |
| `first_latency_ms` | the duration of that first successful request (cold path) |
| `ready_ms` | the first `200` of the readiness probe |
| `jvm_uptime_at_ready_ms`, `spring_ready_ms` | from the application's own `BENCH_READY` line (bench-app) |
| `spring_started_s`, `process_running_s` | from Spring's "Started ... in X seconds" line |
| `crac_restored_ms` | if there is a CRaC restore log |
| `rss_ready_mb`, `rss_peak_mb`, `rss_after_load_mb` | total RSS of the process tree (0.5 s sampling); java is included even behind a wrapper script |
| `load.*` + `warmup.csv` | per second `requests, errors, p50, p90, p99, max` |

The load generator is **open loop**: requests are scheduled at a fixed rate and latency is measured from the
*scheduled* send time. A JVM pausing for JIT, GC or class loading does not lower the load; it shows up in p99
(no coordinated omission). `--rate 0 --concurrency N` gives a closed loop.

Output: `results/<name>/<time>/` with `summary.json` (median/min/max across runs) and per run
`run-N/{app.log, run.json, warmup.csv, rss.csv}`.

```
--runs 3            how many times to start from scratch
--duration-s 60     load duration per run (0 = startup only)
--rate 200          requests/s (open loop); 0 = closed loop (--concurrency)
--probe-path / --ready-path
--poll-ms 5         polling interval during startup
--loadgen-args "--max-in-flight 256 --bucket-ms 500"
```

Measurement notes:

- The load generator and the application run on the same machine; the load generator's own JVM is limited to
  `-Xmx256m -XX:+UseSerialGC` (`--loadgen-jvm-opts`). `lab.py --cpus N` binds them to different cores (Linux/Windows).
- Startup is polled every 5 ms; this is both the resolution and a small CPU load.
- Results in containers/VMs are noisy; increase `--runs` and look at the median.

## Your own project (`lab-target.json`)

Put a `lab-target.json` in the service's repository and run `lab.py` there:

```bash
cd <service-repo>
python3 <jvm-startup-warmup>/scripts/lab.py run --target lab-target.json --mode plain,aot-trained --runs 3 --label first
```

The file only describes how the developer already builds and starts the application (fields and example:
`scripts/targetfile.py`, `examples/spring-petclinic/lab-target.json`). `lab.py` adds nothing to it:

- **Database:** `lab.py` asks for no connection details, creates no tables and resets no data. The application connects
  with its own settings (e.g. a config server). The report says "the application's own connection, not reset".
- **Build:** `{mvnw}` in `build.cmd` is the Maven `lab.py` picks (`--maven`, else `mvn` on PATH, else the service's
  `mvnw`), `{gradlew}` the service's Gradle wrapper; the build runs with `JAVA_HOME` = the `java` on PATH.
- **Launch settings (optional):** `launch.jvm_opts`, `args`, `env` are used unchanged in training, verification and
  every run (an AOT cache wants the same options in training and at run time). They are only needed if the application
  is started with something more than `java -jar` today: `lab.py` starts it itself and sees no settings of an IDE,
  a script or a pipeline.
- **A secret in the launch settings:** write `${NAME}` instead of the value, for example `-Dsome.password=${NAME}`,
  and set `NAME` in your shell. The value is read when the application is started. Plan, stamps, manifest and report
  keep the `${NAME}`, and the value is taken out of the files in which the JVM records its own command line (training
  log, `compilation.xml`, `recording.jfr`). `diagnose` then looks for the values in the last two files, and its report
  warns if one is still there. As with any `-D` option, other users of the machine can see it in the
  process list while the application runs, and `lab.py` does not check what the application itself logs.
- **Load:** the `requests` list, needed only for a load and for a cache trained with one. Every request that can change
  data (anything but GET/HEAD/OPTIONS) needs `"write": true`; whether writes happened is recorded in the session.
- **Login:** `"headers": {"Authorization": "Bearer ${ORDERS_TOKEN}"}` is sent with the first request and the load.
  `${NAME}` is read from the environment when the request is sent; if it is not set, nothing starts. No header value is
  written to the plan or the results, only its name. `lab.py` does not log in or renew a token: it must be valid for the
  whole session. The summary counts the answers to the load by HTTP status. If every request of a load fails, training
  or run is an error instead of a result.
- **Spring AOT modes** run only if `build_spring_aot` is given; otherwise they are left out with the reason.
- **Outputs** go to the service's build folder (`target/aot-lab/` or `build/aot-lab/`), results to `.../aot-lab/results/`.
- The cache is trained on this machine, against this database and with these requests; the report states this as a fact.

## CPU count (`--cpus`)

An axis such as `--cpus 2,8`: the application starts with N CPUs in training and in runs (0 = no limit, the default).
A cache trained with N is a separate file (`aot-t60-cpu2.aot`); N is part of its recipe.

```bash
python3 scripts/lab.py run --mode plain,aot-trained --cpus 2,8 --runs 3 --label cpu
```

The mechanism depends on the OS and is recorded as a fact (`manifest.json` -> `cpus`, a `cpuN` line in the report):

- **Linux, Windows (affinity):** the application process is bound to specific CPUs; the load generator runs on the
  remaining CPUs (if none remain it is not bound, and this is recorded). A bound JVM is asked how many processors
  it sees; if that differs from N (e.g. JDK 25 on Windows reads job objects, not the process affinity; measured),
  `-XX:ActiveProcessorCount=N` is added too and the count seen with affinity alone is recorded.
- **macOS:** there is no interface to bind a process to CPUs. Only `-XX:ActiveProcessorCount=N` is given: the JVM
  believes it has N CPUs (GC/JIT thread counts follow) but runs on all cores. The report says so.
- For every N a small JVM is started the same way and asked how many processors it sees
  (`scripts/java/CpuProbe.java`, `jvm_sees`).

## Diagnosis run (`lab.py diagnose`)

For the question a measurement run does not answer: what did the JVM do? Same configs, same artifacts, same load,
but every config starts **once** with diagnostic output on. That output changes timings, so the report has no
durations: only counts and lists. Durations come from `run`. The report does not interpret.

```bash
python3 scripts/lab.py diagnose --mode plain,aot-trained --label first     # results/lab/<time>-diag-first/report.md
python3 scripts/lab.py diagnose --target lab-target.json --mode plain,aot-trained --duration-s 30
```

| Source | How | In the report |
|---|---|---|
| `class-load.log` | `-Xlog:class+load` | Loaded classes until ready / during load / after load, by source: `cache` (`shared objects file`: CDS archive or AOT cache), `jdk` (`jrt:/`), `jar` (jar or directory), `other`. Per package, from the cache or not. |
| `aot.log` | `-Xlog:aot*=warning` (`cds*` for CDS) | Warnings and errors about the cache, verbatim. Only for configs with a cache. |
| `compilation.xml` | `-XX:+LogCompilation` | Compilations by compiler and tier (same three periods), 10-second slices during load, methods going to C2 (tier 4) in the last slice, deoptimizations and reasons. |
| `recording.jfr` | `jcmd <pid> JFR.start settings=profile` **after ready**; `JFR.stop` after load | Event counts; read the file with `jfr view` / `jfr print`. |

- **Why JFR is not started at launch:** `-XX:StartFlightRecording` adds the `jdk.jfr` module; the module graph no longer
  matches training and the JVM does not use the AOT cache at all (measured on JDK 25.0.5.1: `Mismatched values for
  property jdk.module.addmods`). `-Xlog:class+load` and `LogCompilation` keep the cache usable (same measurement).
- **Periods:** "ready" = the JVM uptime of the last class log line when readiness returned `200`; "end of load" =
  `jcmd VM.uptime` after the load.
- Files can be large (bench-app, 30 s load: ~75 MB per config, mostly `compilation.xml`).
- `facts.json` (per config) and `diag.json` (all) are the untruncated, machine-readable form of the report.
  `lab.py report <session>` rewrites a diagnosis session's report too.

## Run kind and cost

Every session's `manifest.json` has `run_kind`: `measure` (`lab.py run`) or `diagnose` (`lab.py diagnose`).

For every config, `configs[].cost` records the cost of each artifact it uses, taken from the artifact's stamp file
(`*.stamp.json`) written when it was produced; nothing is measured again:

| Field | What |
|---|---|
| `build_s` | jar build, extract or cache training (JVM start, training load, shutdown) |
| `size_mb` | jar, extract folder or cache file |
| `built`, `built_this_session` | when it was produced; whether in this session or reused |

## Running with a given cache (`aot-provided`, `--cache`)

To measure or diagnose with an AOT cache produced elsewhere (CI, another machine, by hand). In this mode `lab.py` trains
no cache; it sets up the application's extract layout and uses the given file with `-XX:AOTCache=`.

```bash
python3 scripts/lab.py run      --mode plain,aot-provided --cache /path/app.aot --label ci-cache
python3 scripts/lab.py diagnose --mode aot-provided,aot-trained --cache /path/app.aot
```

- **Before the runs** the JVM is asked whether the run command can use this cache (`-XX:+PrintSharedArchiveAndExit`,
  the same check as `doctor --cache`). If the answer is not `valid`, the session stops with the JVM's own reason lines,
  because a default run would silently start without the cache and measure that. Then an `-XX:AOTMode=on` start is made.
- **Record:** `manifest.json` -> `provided_cache` (file, the JVM's answer, recorded classpath, `aotmode_on`) and in each
  config's `cost` the path, size, mtime and sha256.
- The cache must have been trained with the jars of the extract layout `lab.py` sets up (path, order, mtime); if the jar
  is rebuilt the JVM rejects the cache and the session stops.
- Without `--cache`, `aot-provided` is left out of the session (also with `--mode all`) and the log says why.

## Windows

The scripts also run on Windows (Python standard library only). Differences are recorded as facts:

- **Stopping:** SIGTERM on Linux/macOS, a Ctrl+C event on Windows (the application starts in its own hidden console,
  Ctrl+C goes only there). Both run the JVM's normal shutdown path, where the AOT cache is written. If time runs out
  the process is killed. How it ended: `run.json` -> `stop`, for training `*.aot.stamp.json` -> `train_stop`.
- **Memory:** on Windows the working set is read instead of RSS. Field names (`rss_*`) stay; what was measured is in
  `manifest.json` -> `host.memory_metric` (`rss` | `working_set`).
- **loadavg:** does not exist on Windows; recorded as `null`.
- **Keeping awake:** `caffeinate` on macOS, `SetThreadExecutionState` on Windows (`host.keep_awake`).
- Database: without Docker (or with Docker running only Windows containers) the H2 server is picked.

## Limitations

- After `kill -9` of `lab.py`, the processes it started (application, training JVM, load generator, H2 server) keep
  running until they end or are stopped; the lock does not cover them, and they use CPU during the next session.
- `--cpus` does not use a Linux cgroup CPU quota (the mechanism of an OpenShift/Kubernetes CPU limit). Affinity limits
  the number of cores, a quota limits time; the JVM may behave differently (thread counts, throttling).

## Tests

```bash
python3 -m unittest discover -s scripts/tests -v
```
