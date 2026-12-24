---
name: jvm-startup-warmup
description: Measures and diagnoses how a JVM or Spring Boot application gets to full speed (startup time, the first request, the warmup curve and their memory cost) with deterministic scripts that report facts only, and runs hands-on experiments with the JDK AOT cache (Project Leyden), AppCDS, Spring AOT, self-warmup, CPU counts and JIT settings on a bundled sample app, the developer's own project, or a given jar. Use when a Java service starts slowly, the first requests after a deploy, restart or scale-out are slow or time out, p99 latency is high for the first minutes, readiness passes before the app is warm, someone asks whether AOT cache, CDS, Leyden or Spring AOT would help or what blocks them (Java agents, --add-opens, GC choice, JDK build), or wants to learn these techniques by experiment, even if they do not name them. Not for GC tuning, memory leaks, build speed or framework upgrades.
license: Apache-2.0
compatibility: Requires Python 3.8+, git (the skill folder must be a git clone) and a JDK on PATH; the sample app builds with Maven, a developer's project with its own build. Runs local builds and measurements that keep the CPUs busy. Docker optional.
---

# jvm-startup-warmup

The scripts build, run and measure, and state what they observed. You read the project, explain, form hypotheses and
propose experiments. The developer decides. Paths below are relative to this skill's folder; every script explains
its options with `--help`. Run a script as a command of its own, without `cd` or other commands around it: permission
rules that allow the script can refuse the chain.

## Who knows what

- **The scripts know what they observed themselves.** Numbers, durations and "not known" come only from their output
  and files; "a few minutes" is a duration too. `run --dry-run` and `diagnose --dry-run` print a `## Plan`, a finished
  `run` prints a `## Summary`: show that block whole, unchanged and untranslated, so that the developer can tell its
  words from yours.
- **You read the project.** The scripts do not read it. Name file and line for what you say about it.
- **The developer knows what is not in the repository**, for example deployment files or limits.
  Say that you looked and did not find it, and ask. Do not fill the gap with what is usual.
- **Everything else you say is inference.** Mark it, and say what would test it.
- **Knowledge can be out of date, yours and any document's.** For a JDK release, `-XX` flag or framework version you are
  not sure about, ask the JVM (`python3 scripts/lab.py doctor --flags`), then search and cite the source with its date.
  Only call something impossible if the JVM refused it.

## The commands

| in `scripts/` | what it answers |
|---|---|
| `lab.py doctor` | what is there, without starting the application: this machine, its JDK and the `-XX` flags it knows, a jar, the `-XX` options of a start command that this JVM does not know, whether the JVM accepts a cache |
| `lab.py list` | which modes and settings can be measured, which jars and caches are ready |
| `lab.py run` | how long: until the service is ready, before and inside the Spring Boot start, for the first request and until it is warm under load; and the memory |
| `lab.py diagnose` | what the JVM did in that time: classes and where they came from, JIT compilations, messages about the cache. Counts and lists, no times |
| `lab.py build` | nothing by itself: it makes the jars and caches beforehand that `run` and `diagnose` otherwise make |
| `lab.py report <session folder>` | the summary of a finished session again; `report.md` and `manifest.json` in that folder hold the details |
| `startup-steps.py` | how long each step inside the Spring Boot start took, read from a running application that records its startup steps and serves `/actuator/startup`; the sample application does with `-Dbench.startup-trace=true` |

## The conversation

One step per message: start with the answer or with the one decision you need now, then what supports it or could
change it (limits of a result, unknowns, failed runs, cost, risk). Name in a line what you keep for a later step, and
bring it up there.

1. **Facts.** `python3 scripts/lab.py doctor --env`, then the project or the jar. The first result to reach is how the
   service starts today: JDK, form of the jar, CPU and memory limits, every JVM option, profile, argument and variable,
   each with its source.
   Ask now only for what would change this measurement; events and logs of a pod are needed once there is a measured
   time to compare them with.
2. **Today's state.** Measure the service the way it starts today, before any technique: the mode with the same form of
   the jar (`python3 scripts/lab.py list`), and load only if the question is about requests (`--duration-s 0` for
   startup). Say what differs from today's start command. Show the plan, wait for a yes, run, show the summary, say
   what it answers.
3. **Options.** Read `references/questions.md` and answer its questions for what you want to offer; `references/pitfalls.md`
   says what was seen on which version. Offer what could be tried, each with what it needs, costs, risks and would show.
   The developer chooses.
4. **Experiment.** Today's state and the chosen option in the same session: plan, yes, summary.
5. **Meaning.** Before you write, look: what does the application's own log say about the configuration it used, the
   systems it talked to and its errors? Then say what the result says about the hypothesis, what the option would need
   in production, what is still unknown. Then back to 3, or stop.

## Ask first

- Before anything that builds, trains a cache or measures: it keeps the machine busy. For how long is in the plan, as
  far as it is known. Before there is a plan, say that you do not know yet.
- Before creating or changing a file in the developer's project. Never change these scripts to get past an error;
  report what they say.
- Before sending a request that can change data.

## What makes a comparison invalid

- Numbers from different sessions: machine, JDK build, database and load differ. A result on a laptop shows a direction,
  not the time in a pod.
- Launch options that differ between the training of a cache and its use, or between today's start command and the
  measured one. This includes options added to observe something.

## Paths

- **Own project:** `references/OWN-PROJECT.md`.
- **Given jar, or a cache made elsewhere:** `references/GIVEN-JAR.md`.
- **Learning:** the bundled sample application is the default target of `lab.py`, so "today's state" is its mode
  `plain`. Explain a concept when it is needed, then measure it.
