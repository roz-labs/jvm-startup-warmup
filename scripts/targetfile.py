"""
lab-target.json: a service team's own application as a lab.py target (Diagnosis path).

The file lives in the service's repository and describes only how the developer already
builds and starts the application locally. lab.py adds nothing the file does not say:
no database handling (the app connects with its own configuration, e.g. a config server),
no warm-up switch, no data reset. Paths in the file are relative to the file's folder.

  {
    "name": "orders-service",
    "build": {"cmd": ["{mvnw}", "-q", "package", "-DskipTests"], "output": "target/orders-*.jar"},
    "build_spring_aot": {"cmd": ["{mvnw}", "-q", "-Pnative", "package", "-DskipTests"], "output": "..."},
    "jar": "target/orders.jar",                       # instead of "build": a jar that is already built
    "launch": {"jvm_opts": ["--add-opens=java.base/java.lang=ALL-UNNAMED"],
               "args": ["--spring.profiles.active=local"],
               "env": {"CONFIG_SERVER_URL": "http://config.dev.example:8888"}},
    "port_arg": "--server.port={port}",               # default; or "port_env": "SERVER_PORT"
    "management_port_arg": "--management.server.port={mgmt_port}",   # only if it has its own port
    "ready": "/actuator/health/readiness",            # path on the app port, or a URL with {port}/{mgmt_port}
    "first_request": "/api/orders/1",
    "headers": {"Authorization": "Bearer ${ORDERS_TOKEN}"},           # sent with first_request and every request
    "requests": [{"path": "/api/orders?page=0", "weight": 5},
                 {"method": "POST", "path": "/api/orders", "content_type": "application/json",
                  "body": "{...}", "weight": 1, "write": true}],
    "artifacts": "target/aot-lab"
  }

"{mvnw}" in a build command is the Maven lab.py picks (--maven, else mvn on PATH, else the service's mvnw; see
buildtool.py), "{gradlew}" the service's Gradle wrapper. Every build runs with JAVA_HOME = the java on PATH.

"headers" may also be given in one request; there it adds to the common ones or replaces one of the same name.
The readiness URL is called without headers.

${NAME} in a header value or in "launch" (jvm_opts, args, env values) is read from the environment variable NAME when the
request is sent or the application is started: "-Dsome.password=${NAME}". A password or token stays out of
this file, and lab.py prints and records the text above, not the value. If a named variable is not set, nothing starts.

"requests" may be left out: they are the load, and only a load (--duration-s above 0) or a cache trained with one needs
them. "first_request" is always sent, once per start.

A request whose method can change data (anything but GET, HEAD, OPTIONS) must say "write": true.
Whether writes were sent is recorded in the session manifest.
"""
import base64
import json
import os
import re
from pathlib import Path

READ_METHODS = {"GET", "HEAD", "OPTIONS"}
KNOWN = {"name", "build", "build_spring_aot", "jar", "launch", "port_arg", "port_env", "management_port_arg",
         "ready", "first_request", "headers", "requests", "artifacts", "comment"}
ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")  # the same in LoadGen.java


class TargetError(ValueError):
    pass


def load(path):
    """Read and check a lab-target.json; return a target profile in lab.py's shape."""
    path = Path(path).resolve()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise TargetError(f"{path}: {e}")
    root = path.parent
    unknown = sorted(set(raw) - KNOWN)
    if unknown:
        raise TargetError(f"{path.name}: unknown field(s) {', '.join(unknown)} (known: {', '.join(sorted(KNOWN))})")
    for k in ("name", "ready", "first_request"):
        if k not in raw:
            raise TargetError(f"{path.name}: '{k}' is required")
    if ("build" in raw) == ("jar" in raw):
        raise TargetError(f"{path.name}: give exactly one of 'build' (build it) or 'jar' (already built)")
    if "build_spring_aot" in raw and "build" not in raw:
        raise TargetError(f"{path.name}: 'build_spring_aot' needs 'build' (a given jar has one variant only)")
    if "port_arg" in raw and "port_env" in raw:
        raise TargetError(f"{path.name}: give 'port_arg' or 'port_env', not both")

    T = {
        "name": raw["name"], "kind": "project", "file": str(path), "_root": root,
        "jar_name": "app.jar",
        "artifacts": raw.get("artifacts") or _default_artifacts(raw, root),
        "launch": {"jvm_opts": list(raw.get("launch", {}).get("jvm_opts", [])),
                   "args": list(raw.get("launch", {}).get("args", [])),
                   "env": dict(raw.get("launch", {}).get("env", {}))},
        "ready_path": raw["ready"],
        "probe_path": raw["first_request"],
        "headers": _headers(path.name, "headers", raw.get("headers", {})),
        "requests": _requests(path.name, raw.get("requests", []), raw.get("headers", {})),
    }
    if "port_env" in raw:
        T["port_env"] = raw["port_env"]
    else:
        T["port_arg"] = raw.get("port_arg", "--server.port={port}")
    if raw.get("management_port_arg"):
        T["management_port_arg"] = raw["management_port_arg"]
    if "build" in raw:
        variants = {"plain": _build(path.name, "build", raw["build"])}
        if "build_spring_aot" in raw:
            variants["saot"] = _build(path.name, "build_spring_aot", raw["build_spring_aot"])
        T["build"] = {"cwd": ".", "clean": [], "variants": variants, "checks": {}}
        T["source"] = {"tree": "", "watch": ["."]}
    else:
        jar = (root / raw["jar"]).resolve()
        T["given_jar"] = str(jar)
        T["build"] = {"variants": {"plain": {"given": str(jar)}}, "checks": {}}
    return T


def _default_artifacts(raw, root):
    """Inside the build tool's own output folder, which the service's .gitignore already covers."""
    gradle = "{gradlew}" in raw.get("build", {}).get("cmd", []) or (
        not (root / "pom.xml").exists() and any((root / f).exists() for f in ("build.gradle", "build.gradle.kts")))
    return "build/aot-lab" if gradle else "target/aot-lab"


def _build(name, key, b):
    if not isinstance(b, dict) or not b.get("cmd") or not b.get("output"):
        raise TargetError(f"{name}: '{key}' needs 'cmd' (list) and 'output' (jar path, may contain *)")
    return {"cmd": list(b["cmd"]), "output": b["output"]}


def _headers(name, where, headers):
    if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
        raise TargetError(f"{name}: '{where}' must be an object of header names and text values")
    for k, v in headers.items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", k) or re.search(r"[\r\n]", v):
            raise TargetError(f"{name}: '{where}' has an invalid header name or a line break in a value: {k!r}")
        if k.lower() == "content-type":
            raise TargetError(f"{name}: '{where}': give Content-Type as the request's \"content_type\"")
    return dict(headers)


def _merged(common, own):
    """The common headers and the request's own; header names do not depend on upper or lower case."""
    names = {k.lower() for k in own}
    return {**{k: v for k, v in common.items() if k.lower() not in names}, **own}


def env_names(headers):
    return sorted({n for v in headers.values() for n in ENV_REF.findall(v)})


def named_env(T):
    """Every environment variable the target file names: in its launch settings and in its headers."""
    L = T.get("launch") or {}
    texts = [*L.get("jvm_opts", []), *L.get("args", []), *L.get("env", {}).values()]
    texts += [v for h in [T.get("headers") or {}, *(r["headers"] for r in T.get("requests") or [])] for v in h.values()]
    return sorted({n for t in texts for n in ENV_REF.findall(str(t))})


def missing_env(T):
    """Those that are not set (or empty) here."""
    return [n for n in named_env(T) if not os.environ.get(n)]


def expand(text):
    """${NAME} -> its value. Only at the moment a process is started or a request is sent: everything that is printed or
    written (plan, stamps, manifest, report) keeps the text of the target file."""
    return ENV_REF.sub(lambda m: os.environ.get(m.group(1), ""), text)


def expand_all(argv):
    return [expand(str(x)) for x in argv]


def resolved(headers):
    return {k: expand(v) for k, v in headers.items()}


def _requests(name, reqs, common=None):
    if not isinstance(reqs, list):
        raise TargetError(f"{name}: 'requests' must be a list")
    out = []
    for i, r in enumerate(reqs):
        if "path" not in r or not str(r["path"]).startswith("/"):
            raise TargetError(f"{name}: requests[{i}] needs a 'path' starting with /")
        method = str(r.get("method", "GET")).upper()
        write = bool(r.get("write", False))
        if method not in READ_METHODS and not write:
            raise TargetError(f"{name}: requests[{i}] {method} {r['path']} can change data: "
                              f"add \"write\": true to send it (it is then recorded as a write)")
        weight = int(r.get("weight", 1))
        if weight < 1:
            raise TargetError(f"{name}: requests[{i}] weight must be >= 1")
        out.append({"method": method, "path": r["path"], "content_type": r.get("content_type"),
                    "body": r.get("body"), "weight": weight, "write": write,
                    "headers": _merged(common or {}, _headers(name, f"requests[{i}].headers", r.get("headers", {})))})
    return out


def requests_tsv(reqs):
    """The request list in LoadGen's --requests format (tab separated, body and headers in base64). Header values keep
    their ${NAME}: LoadGen reads the environment itself, so no token is written to this file."""
    lines = ["# weight\tmethod\tpath\tcontent type\tbody (base64)"]
    for r in reqs:
        body = "-" if r["body"] is None else base64.b64encode(str(r["body"]).encode("utf-8")).decode()
        fields = [str(r["weight"]), r["method"], r["path"], r["content_type"] or "-", body]
        if r["headers"]:
            fields.append(base64.b64encode("\n".join(f"{k}: {v}" for k, v in r["headers"].items()).encode()).decode())
        lines.append("\t".join(fields))
    return "\n".join(lines) + "\n"


def load_facts(reqs):
    """What the session's load did (manifest)."""
    total = sum(r["weight"] for r in reqs)
    headers = {}
    for r in reqs:
        for k, v in r["headers"].items():
            headers[k] = sorted({*headers.get(k, []), *env_names({k: v})})
    return {"headers": headers,  # name -> the environment variables its value comes from; never the value
            "source": "lab-target.json requests", "requests": len(reqs),
            "writes": any(r["write"] for r in reqs),
            "write_share": round(sum(r["weight"] for r in reqs if r["write"]) / total, 3) if total else 0.0,
            "list": [f"{r['method']} {r['path']} x{r['weight']}" + (" (write)" if r["write"] else "") for r in reqs]}
