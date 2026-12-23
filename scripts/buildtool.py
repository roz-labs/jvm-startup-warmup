"""
Which build tool and which JDK lab.py builds a jar with (facts, standard library only).

Maven, in this order:
  --maven <path>  >  mvn on PATH  >  the project's Maven wrapper (mvnw / mvnw.cmd)
A Maven installed on the machine uses the machine's own settings.xml (company mirror, proxy); a wrapper downloads
Maven from the address in .mvn/wrapper/maven-wrapper.properties, which a company network may block.

The JDK of the build: Maven and Gradle compile with JAVA_HOME, while lab.py measures with the java on PATH. lab.py
builds with JAVA_HOME = java.home of the java on PATH, so the jar is compiled by the JDK it is measured on.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

WINDOWS = os.name == "nt"


def _run(cmd, env=None, timeout=300):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", env=env, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "", str(e)


def java_home(java="java"):
    """java.home of `java` (the java on PATH by default), as the JVM reports it; None if it cannot be read."""
    rc, _, err = _run([java, "-XshowSettings:properties", "-version"])
    m = re.search(r"^\s*java\.home = (.+?)\s*$", err or "", re.M)
    return m.group(1) if m else None


def build_env(home):
    """Environment for a build: JAVA_HOME = home (the JDK of the measurements), everything else as is."""
    env = dict(os.environ)
    if home:
        env["JAVA_HOME"] = home
    return env


def wrapper(project_dir):
    w = Path(project_dir) / ("mvnw.cmd" if WINDOWS else "mvnw")
    return w if w.is_file() else None


def pick_maven(given=None, project_dir=None):
    """{"path", "how": given|PATH|wrapper} or {"error"}; the order is in the module docstring."""
    if given:
        p = Path(given).expanduser()
        if p.is_dir():  # a Maven home: its bin/mvn
            p = p / "bin" / ("mvn.cmd" if WINDOWS else "mvn")
        if not p.is_file():
            return {"error": f"--maven {given}: no such file"}
        return {"path": str(p.resolve()), "how": "given (--maven)"}
    on_path = shutil.which("mvn")
    if on_path:
        return {"path": on_path, "how": "mvn on PATH"}
    w = wrapper(project_dir) if project_dir else None
    if w:
        return {"path": str(w.resolve()), "how": "project wrapper (no mvn on PATH)"}
    return {"error": "no Maven: no --maven, no mvn on PATH" + (f", no {w or 'mvnw'} in {project_dir}" if project_dir else "")}


def maven_version(path, env=None):
    """What `<maven> -v` says: {"version", "runtime", "home"}; a wrapper may download Maven on its first call."""
    rc, out, err = _run([path, "-v"], env=env)
    text = out + err
    m = re.search(r"Apache Maven (\S+)", text)
    if rc != 0 or not m:
        return {"error": f"{path} -v failed (exit {rc}): " + " ".join(text.strip().splitlines()[-3:])[:300]}
    f = {"version": m.group(1)}
    if r := re.search(r"^Java version: (.+)$", text, re.M):
        f["runtime"] = r.group(1).strip()  # the JDK Maven runs (and compiles) with
    if h := re.search(r"^Maven home: (.+)$", text, re.M):
        f["home"] = h.group(1).strip()
    return f


def facts(given=None, project_dir=None, java="java"):
    """Everything lab.py would decide for a Maven build, without building: for doctor --env and the manifest."""
    home = java_home(java)
    m = pick_maven(given, project_dir)
    if "path" in m:
        m.update(maven_version(m["path"], build_env(home)))
    return {"maven": m, "build_java_home": home, "java_home_env": os.environ.get("JAVA_HOME")}
