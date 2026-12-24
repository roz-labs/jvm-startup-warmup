# Pitfalls that were seen, each with the version it was seen on

What was tried or read, on which version, and what happened. An entry stays true for the version it names and says nothing
about another one: a later JDK, another vendor's build or a newer framework can behave differently. For the versions in front
of you ask the JVM (`doctor --flags`, `doctor --cmd ... --cache`, a run) and the documentation of that release, and give
the version with every entry you use. What is not listed was not tried.

## JDK AOT cache: what a run may change

Tried on 2026-12-24 with Temurin 25.0.5.1, 26.0.2.1 and 27.0.1.1 on Linux x64: a tiny program (one jar and two libraries),
cache trained with G1 on a machine with 4 CPUs and 15 GB. Whether the application runs and whether it uses the cache are
two questions. In the default mode the application ran in every row below, also without the cache. The cells say what
came from the cache:

- **used**: nearly all classes, and on 26 and 27 also the JVM's own ready-made machine code (its "AOT code cache").
- **classes only**: nearly all classes, but the JVM refused that machine code. `-Xlog:aot*=debug` says so, the default output
  does not.
- **not used**: nothing.

With `-XX:AOTMode=on` the JVM stops instead of running where a cell says "not used" or "stops".

| Only the run has it, the training did not | 25 | 26 | 27 |
|---|---|---|---|
| `-D` property, `-Xss2m`, `-XX:MaxRAMPercentage=50`, `-XX:ActiveProcessorCount=2` | used | used | used |
| `-Xmx512m`, `-XX:+UseSerialGC`, `-XX:+UseParallelGC` | used | classes only | classes only; `AOTMode=on` stops |
| `-XX:+UseZGC`, `-XX:-UseCompressedOops` | not used | not used | not used |
| `--add-opens`, `--add-exports`, `--add-reads`, `--enable-native-access` | not used | not used | not used |
| `-javaagent` (an agent that changes no class), `-XX:StartFlightRecording` | not used | not used | not used |
| jars in another folder, modification times kept | used | used | used |
| jars with other modification times, application jar renamed | not used | not used | not used |

How much startup time "classes only" costs against "used" was not measured.

| Training and run both have it | 25 | 26 | 27 |
|---|---|---|---|
| `-Xmx512m`, `-XX:+UseSerialGC` | used | used | used |
| `-XX:+UseZGC` | used, fewer classes (772 of 775; 871 with G1) | used | used |
| `--add-opens`, `--add-exports`, `--add-reads`, `--enable-native-access`, `--add-modules` | used | used | used |
| `-javaagent` (an agent that changes no class) | used | used | used |
| `-XX:StartFlightRecording` | used for about half of the classes | same | same |

An agent that rewrites classes, as monitoring agents do, was not tried. JEP 483, written for JDK 24, still says that
`--add-exports`, `--add-opens` and `--add-reads` must not be used and that ZGC is not supported.

## JDK AOT cache: other observations

| What was seen | Where | Date |
|---|---|---|
| A cache trained with Zulu 25.0.5.1 was refused by Temurin 25.0.5.1: "created by a different version or build of HotSpot". | `doctor --cache` | 2026-12-21 |
| Form of the jar: a cache trained and used with the fat jar worked, but less. Median time until ready 3915 -> 2789 ms with the fat jar, 3607 -> 1949 ms with the extracted one. The Spring Boot 4.2.0 documentation says that the cache has no effect without the extracted form. | bench-app, Temurin 25.0.5.1, Linux x64, 5 starts each, trained by a start without requests | 2026-12-22 |
| When the cache was not used, no class came from the JDK's own archive either (0 of 9,345; without the cache option 1,444 of 9,330). The start was not measurably slower for it (median 3023 against 2976 ms, 8 starts each, the ranges overlap). | bench-app, Temurin 25.0.5.1, Linux x64 | 2026-12-23 |
| A cache trained with G1 and `-Xmx2g` was not used by G1 with `-Xmx40g`: such a heap turns compressed object pointers off. | tiny program, Temurin 25.0.5.1, 26.0.2.1, 27.0.1.1, Linux x64 | 2026-12-21 |
| JFR started later with `jcmd <pid> JFR.start`, `-Xlog:class+load` and `-XX:+LogCompilation` left the cache in use. | Temurin 25.0.5.1, Linux | 2026-12-21 |
| The first request took 127 ms with a cache trained by a start without requests and 50 ms with one trained under load. | bench-app, Zulu 25.0.5.1, Mac | 2026-12 |

## Spring AOT (`process-aot`, `-Dspring.aot.enabled=true`)

| What was seen | Where | Date |
|---|---|---|
| The documentation says: the classpath and the beans are fixed at build time, `@Profile` and profile-specific configuration have limitations, and properties that decide whether a bean is created (`@ConditionalOnProperty`, `.enabled`) are not supported at run time. | [Spring Boot 4.2.0 documentation](https://docs.spring.io/spring-boot/reference/packaging/aot.html) (the link leads to the current version) | 2026-12-24 |

## Measurements on bench-app

Of one application and one machine each; whether another application behaves the same is open.

| What was seen | Where | Date |
|---|---|---|
| A self-warmup before readiness (`--warmup 300`) cut the first request from 112 to 2.7 ms and added 430 to 610 ms to the time until ready. Only GET requests were sent; whether other paths got faster was not measured. | Zulu 25.0.5.1, Mac | 2026-12 |
| With the connection pool's default settings part of the first request was opening database connections. | HikariCP, JDK 25 | 2026-12 |
| C1 only (`-XX:TieredStopAtLevel=1`) showed no higher latency at 200 requests per second. Higher load and CPU per request were not measured. | Zulu 25.0.5.1, Mac | 2026-12 |
