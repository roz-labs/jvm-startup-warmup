"""
Target profile: bench-app, the sample application of this repo (Lab path).

A *target* is the application lab.py builds and measures. Everything lab.py knows
about the application itself lives in its profile; lab.py and lab_config.py only
hold what is the same for every Spring Boot jar (modes, axes, metrics, load settings).

The profile is plain data: no functions, so a later profile can come from a file
the service team writes. Paths are relative to the repository root.

bench-app is a teaching tool. Its parts (self-warmup runner, seeded Postgres template,
LoadGen endpoints) are not a recipe for a real service: for another jar, lab.py adds
nothing the profile does not declare.
"""

TARGET = {
    "name": "bench-app",
    "kind": "lab",  # "lab" = sample jar for learning; a team's own jar will be "diagnosis"

    # Source tree: fingerprinted with git so a fresh jar is reused and a changed one rebuilt.
    "source": {
        "tree": "assets/bench-app",           # git rev-parse HEAD:./<tree> (relative to the skill folder)
        "watch": ["assets/bench-app/src", "assets/bench-app/pom.xml"],  # uncommitted changes here need --allow-dirty
    },

    # How each jar variant is built. "plain" = normal build, "saot" = with Spring AOT (modes pick one).
    # {java_release} = java.specification.version of the java on PATH (the JDK the jar is measured on).
    # LAB_MVN_ARGS (environment) is appended to every build command, e.g. "-o" for an offline build.
    "build": {
        "cwd": "assets/bench-app",
        "clean": ["assets/bench-app/target/classes", "assets/bench-app/target/spring-aot"],  # removed before every build
        "output": "assets/bench-app/target/bench-app.jar",
        "variants": {
            "plain": {"cmd": ["{mvnw}", "-q", "package", "-DskipTests", "-Djava.version={java_release}", "{extra}"]},
            "saot":  {"cmd": ["{mvnw}", "-q", "package", "-DskipTests", "-Djava.version={java_release}", "{extra}", "-Paot"]},
        },
        # zip entry substring -> expected count, checked after every build ("== 0", "> 0", ">= 3" ...)
        "checks": {
            "plain": {"__BeanDefinitions": "== 0"},
            "saot":  {"__BeanDefinitions": "> 0"},
        },
    },

    # Where built artifacts (jars, extract layout, CDS archive, AOT caches) and their stamps go.
    "artifacts": "assets/bench-app/target/lab",
    "jar_name": "bench-app.jar",

    # How the app is reached once started. The port is passed in this environment variable.
    "port_env": "PORT",
    "ready_path": "/actuator/health/readiness",
    # Cold request, sent once readiness is 200. Product 1000 is outside the ids the self-warmup
    # touches (WarmupRunner: 1..400), so it is a @Cacheable miss in every config and +w300 is not flattered.
    "probe_path": "/api/products/1000",

    # App arguments per lab_config axis that needs the app's cooperation. An axis whose key is
    # missing here cannot be used with this target (lab.py stops with an error).
    "axis_args": {
        "warmup": ["--bench.warmup.requests={value}"],  # bench-app's own WarmupRunner
    },
    # Log line the self-warmup prints when done; groups: requests, concurrency, errors, tookMs.
    "warmup_log_re": r"BENCH_WARMUP requests=(\d+) concurrency=(\d+) errors=(\d+) tookMs=(\d+)",

    # Persistent database that lab.py creates and owns (scripts/labdb.py): Postgres in a local
    # container when Docker answers, otherwise H2 as a TCP server in its own JVM (no Docker).
    # lab.py builds a template database once (schema + deterministic data) and restores the run
    # database from it before every measured run and every cache training, so all runs see the same data.
    "db": {
        "user": "bench", "password": "bench",
        "template": "bench_template", "run_db": "bench", "warm_db": "bench_warm",
        "backends": {
            # driver_jar: file name prefix of the JDBC driver inside the app jar (BOOT-INF/lib)
            "postgres": {"container": "jvm-startup-warmup-pg", "image": "postgres:17", "port": 55432, "driver_jar": "postgresql-"},
            "h2": {"port": 55433, "driver_jar": "h2-", "server_jvm_opts": ["-Xmx512m"]},
        },
        # environment variable -> value the app reads its connection from ({url}, {user}, {password}, {kind})
        "env": {"DB_URL": "{url}", "DB_USER": "{user}", "DB_PASSWORD": "{password}"},
        # app arguments for the one-time seeding start (plain jar, exits on refresh)
        "seed_args": ["--spring.sql.init.mode=always", "--bench.seed.enabled=true"],
        # one row summary written to the template stamp and the session manifest
        "summary_sql": "select (select count(*) from product) || ' products, ' || (select count(*) from customer) "
                       "|| ' customers, ' || (select count(*) from purchase_order) || ' orders'",
    },

    # Traffic for AOT cache training, the warm client instance and measured load: assets/loadgen/LoadGen.java,
    # which knows bench-app's endpoints. A target-specific load source comes in a later step.
    "load": "bench-loadgen",
}
