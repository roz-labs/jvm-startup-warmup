#!/usr/bin/env python3
"""
Print the slowest Spring startup steps of a running app.

The app must record its startup steps (Spring Boot's BufferingApplicationStartup)
and serve GET /actuator/startup without a login. bench-app does when it is started
with -Dbench.startup-trace=true (and without -Dspring.aot.enabled=true: with Spring
AOT the startup endpoint is decided at build time and is not registered).

    scripts/startup-steps.py [--url http://localhost:8080] [--top 20]
"""
import argparse
import json
import urllib.request


def seconds(iso):  # "PT0.123S"
    return float(iso[2:-1]) if iso and iso.startswith("PT") and iso.endswith("S") else 0.0


ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--url", default="http://localhost:8080")
ap.add_argument("--top", type=int, default=20)
a = ap.parse_args()

with urllib.request.urlopen(a.url.rstrip("/") + "/actuator/startup") as r:
    events = json.load(r)["timeline"]["events"]

print(f"{'ms':>7}  step  [tag]")
for e in sorted(events, key=lambda e: seconds(e.get("duration")), reverse=True)[: a.top]:
    step = e["startupStep"]
    tag = next((t["value"] for t in step.get("tags", [])), "")
    print(f"{seconds(e.get('duration')) * 1000:7.0f}  {step['name']}  {tag[:90]}")
print("\nNote: steps are nested; 'spring.context.refresh' contains the others, so durations do not add up.")
