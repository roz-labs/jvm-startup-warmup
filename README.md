# jvm-startup-warmup

An agent skill that measures how a JVM or Spring Boot service gets to full speed: how long it takes to start, how slow
the first requests are and how much memory that costs. You talk to your coding agent. It measures on your machine, shows
you the result and helps you try what could make it faster, for example the JDK AOT cache (Project Leyden), AppCDS or
Spring AOT.

The numbers come from the scripts in this repository, which report only what they observed. The agent reads your project,
explains and proposes. You decide what is tried.

A real session on the sample application, from the first question to a measured result (1.5 minutes, no sound; waiting is
sped up and some parts are left out):

https://github.com/user-attachments/assets/078d3ed3-0c59-4c02-8579-d5f7ff06759e

The video uses 1 start per measurement to stay short. Use 5 or more for a decision.

## Get it

Clone it, with this folder name, into the place where your agent looks for skills:

```bash
git clone https://github.com/roz-labs/jvm-startup-warmup
```

- It has to be a git clone. A downloaded ZIP does not work.
- You need Python 3.8+, git and a JDK on the PATH. Which techniques can be tried depends on the JDK; the scripts ask the
  JVM itself.
- Docker is optional.

The skill follows the [Agent Skills](https://agentskills.io) format. So far it has been tried with Claude Code on a Mac,
not with other agents. The scripts run on macOS, Linux and Windows; their newest changes have not been tested on Windows
yet.

## Ask

Use your own words, in your own language. For example:

| You want to | Ask |
|---|---|
| look at your service | "This service starts slowly. Measure how it starts today, then show me what we could try." |
| know if a technique helps | "Would an AOT cache help this service, and what would we need for it in production?" |
| look at the first requests | "The first requests after a deploy are slow. How long does it take until the service is warm?" |
| check a jar | "What do you see in this jar and this start command? Do not start it yet." |
| learn | "I have never used an AOT cache. Explain it briefly, then let me try it on the sample application." |

## What happens then

1. **Facts.** The agent reads your project, the machine and the JDK, without starting your application. It asks you for
   what it cannot find there, such as the CPU and memory limits of your pods.
2. **Today's state.** It first measures the service the way it starts today. You see a plan before that: what would run,
   how long each step takes as far as that is known, what is written where. **Nothing is built or measured before your
   yes.**
3. **Options.** It shows what could be tried, what each option needs, costs and risks. You choose.
4. **Experiment.** Today's state and your choice are measured in the same session, again after a plan and your yes.
5. **Meaning.** The agent says what the result means, what the option would need in production and what is still unknown.

The plan and the summary of a measurement are written by the scripts, in English, and the agent shows them unchanged.
Everything around them is the agent's own reading.

For your own service the agent proposes a small file, `lab-target.json`, that says how you build and start the service
and which requests may be sent. You see it before it is written.

- Your service connects to its database with its own settings, and the scripts do not reset its data.
- A password or token does not go into the file. It says `${NAME}`, and the value is read from that environment variable.
- A request that can change data is sent only if it is marked as a write in the file. You decide that.

## What you get

Every session leaves a folder with a report. This is a part of a real one:
[Komga](https://github.com/gotson/komga), 5 starts per configuration, no load, Apple M1, Zulu JDK 25.0.5.1.

| config | runs | ready ms | first request ms | memory when ready MB |
|---|---:|---:|---:|---:|
| extracted | 5 | 5092 (5057–5176) | 110.3 (104.6–121.3) | 464 (455–483) |
| aot-cache | 5 | 2823 (2780–2970) | 100.4 (96.8–103.4) | 569 (517–576) |

Each cell is the median and, in brackets, the lowest and highest run. `extracted` is how Komga's image starts it: the
unpacked jar. `aot-cache` is the same with an AOT cache. The service was ready in a little over half the time and used
more memory. The cache took 15 seconds to train and 166 MB on disk.

The first request became only a little faster. This cache was trained by a start that received no requests, so it knows
the startup and not the code that answers requests. The mode `aot-trained` trains under load instead; it was not part of
this session.

The report also has the exact commands, the machine, the JDK, the runs that failed and what was not measured.

## Good to know

- **Numbers from a laptop are not production numbers.** They show a direction. Compare configurations within one session,
  not numbers from different sessions.
- **Only the JVM process on this machine is measured.** Image pull, scheduling, probes and the CPU limit of a pod are
  outside the measurement.
- **The start is split in two:** before Spring Boot and inside the Spring Boot start. The time of each step inside it is
  available only if the application records its startup steps and serves `/actuator/startup`.
- **A comparison shows how much faster, not why.** Whole configurations are compared.
- **Measuring keeps the CPUs busy.** Only one session runs at a time, and not on battery power unless you allow it.
- **Your project has to be a git repository without uncommitted changes** when the scripts build it. For a trial they can
  be allowed (`--allow-dirty`).
- **After a `kill -9` of the scripts** the application they started keeps running until you stop it.

## Without an agent

The same scripts work by hand, here with the sample application:

```bash
python3 scripts/lab.py doctor --env                                       # facts about this machine
python3 scripts/lab.py run --mode plain,aot-cache --runs 3 --duration-s 0 --label first --dry-run    # the plan
python3 scripts/lab.py run --mode plain,aot-cache --runs 3 --duration-s 0 --label first              # measures
```

| Read | For |
|---|---|
| [SKILL.md](SKILL.md) | what the agent is told, and every command |
| [references/HARNESS.md](references/HARNESS.md) | how everything is built, measured and recorded; `lab-target.json` |
| [references/DOCTOR.md](references/DOCTOR.md) | what the facts about a jar, a start command and a machine mean |
| [references/questions.md](references/questions.md) | what to find out before trying a technique, and who can answer it for your versions |
| [references/pitfalls.md](references/pitfalls.md) | pitfalls that were seen, each with the version it was seen on |
| [assets/bench-app](assets/bench-app/README.md) | the sample application |

## License

Apache License 2.0, see [LICENSE](LICENSE).
