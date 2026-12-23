"""
The plan of a session: what `lab.py run --dry-run` and `lab.py diagnose --dry-run` print before anything is built or
started.

It holds what a developer needs to say yes or no: what would run, how long each step takes as far as it is known, what
is written where, what would stop the session, and what the session would leave open. A duration is either this tool's
estimate for the starts, the time the same step took when it last ran here, or "not known". Nothing is run or judged.
"""
import summary

STEPS = {"jar": "build the jar", "ext": "extract the jar", "cds": "make the AppCDS archive", "aot": "make the AOT cache",
         "db": "fill the sample database"}
THINGS = {"jar": "jar", "ext": "extracted jar", "cds": "AppCDS archive", "aot": "AOT cache", "db": "sample database"}


def name(a, names):
    """Two artifacts of one plan never have the same name: build, training and CPUs tell them apart."""
    of = ["Spring AOT build"] if a["variant"] == "saot" else []
    if a["kind"] in ("aot", "cds"):
        of.append(f"trained with {a['train']} s of load" if isinstance(a["train"], int)
                  else "trained by a start without requests")
    if a.get("cpus"):
        of.append(f"{a['cpus']} CPUs")
    return names[a["kind"]] + (f" ({', '.join(of)})" if of else "")


def count(n, thing):
    return f"{n} {thing}{'' if n == 1 else 's'}"


def step_time(a):
    """The last time this step took here (its stamp), else what is certain about it."""
    if a.get("last_s") is not None:
        return f"{a['last_s']:g} s when last done here ({a['last'][:10]})"
    return "not known" + (f", more than {a['train']} s" if isinstance(a["train"], int) else "")


def times(starts, needed, warm_s):
    """starts = (text, duration text); needed = the artifacts to build, in order."""
    L = ["| step | time |", "|---|---|"]
    L += [f"| {name(a, STEPS)} | {step_time(a)} |" for a in needed if a["status"] != "fresh"]
    if warm_s:
        L.append(f"| put load on a second instance of the application, so that the load generator is warm | {warm_s} s |")
    return L + [f"| {starts[0]} | {starts[1]} |"]


def load_text(duration_s, rate, load, diagnose=False):
    if duration_s <= 0:
        return "no load: startup" + ("" if diagnose else " and the first request") + " only"
    requests = (f"{load['requests']} requests from the target file, "
                + ("some of them marked as writes" if load["writes"] else "none marked as a write")
                if "requests" in load else "the sample app's built-in requests")
    return f"{duration_s} s of load at {rate:g} requests/s after each start ({requests})"


def lines(kind, facts, modes):
    """kind = run | diagnose. facts: see lab.plan_facts."""
    n, runs = len(facts["configs"]), facts["runs"]
    load = load_text(facts["duration_s"], facts["rate"], facts["load"], kind == "diagnose")
    L = ["## Plan", "", "Nothing has been built or started yet. "
         + (f"This would time {count(n, 'config')} with {count(runs, 'start')} of a fresh JVM each, in rotating order; "
            f"{load}."
            if kind == "run" else
            f"This would start {count(n, 'config')} once, with class loading, JIT compilation and JFR recorded; {load}. "
            "It gives counts and lists, no durations."), ""]
    L += summary.config_lines(facts["configs"], modes)
    starts = ((count(n * runs, "start"), f"{facts['estimate']} (this tool's estimate)") if kind == "run" else
              (count(n, "start"), "not known"
               + (f"; {facts['duration_s']} s of load in each" if facts["duration_s"] > 0 else "")))
    L += ["", *times(starts, facts["artifacts"], facts["warm_s"])]
    reused = [name(a, THINGS) for a in facts["artifacts"] if a["status"] == "fresh"]
    if reused:
        L += ["", "Already there and reused: " + ", ".join(reused) + "."]
    power = "" if facts["power"] == "n/a" else f"; power: {facts['power']}"
    load1 = "" if facts["loadavg1"] is None else f", load average {facts['loadavg1']:g}"
    L += ["", f"- Machine: {facts['machine']}{power}{load1}. The CPUs are busy during the session.",
          f"- Database: {facts['database']}",
          f"- Writes: {facts['writes']}"]
    if facts["load"].get("headers"):
        L.append(f"- Request headers: {summary.headers_text(facts['load']['headers'])}")
    if facts["stops"]:
        L += ["", "Would stop before anything runs:", ""] + [f"- {s}" for s in facts["stops"]]
    else:
        L.append(f"- Checked, nothing that would stop it: {', '.join(facts['checked'])}")
    left = (summary.not_measured(facts["duration_s"] > 0, configs=n) if kind == "run" else
            ["- how long anything takes: the logging changes it", *summary.not_measured(True)[:1]])
    return L + ["", "Not measured by this:", "", *left]
