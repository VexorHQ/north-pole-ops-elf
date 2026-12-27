#!/usr/bin/env python3
"""Operator side of the elf's authorized action path.

The Sprites connector is read-only (a stop POST through it returns
HTTP 403, proven 2026-12-27), and the Machines API token must never
enter the Sprite. So the elf only *requests* an action: its patrol
brief/journal records an idle allowlisted machine. This operator,
running outside the Sprite where flyctl is already authenticated,
reads that request from the elf's public /api/brief, re-checks the
allowlist itself, and stops the machine with flyctl. Nothing here
can delete anything; stop is the only verb.

Usage:
  python3 elf-operator.py            # dry-run: show what would stop
  python3 elf-operator.py --armed    # actually stop idle allowlisted
Env: ELF_BRIEF_URL, ELF_ALLOW_APPS, FLY_BIN
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone

BRIEF_URL = os.environ.get(
    "ELF_BRIEF_URL",
    "https://elf--hackmas--default--vexordev.sprites.app/api/brief")
ALLOW_APPS = {a.strip() for a in os.environ.get(
    "ELF_ALLOW_APPS", "vexor-elf-workshop").split(",") if a.strip()}
FLY = os.environ.get("FLY_BIN", os.path.expanduser("~/.local/bin/fly"))


def fetch_policy() -> dict:
    """Read the elf's public read-only policy; intersect with our own
    env allowlist so neither side alone can widen who may be stopped."""
    url = BRIEF_URL.replace("/api/brief", "/api/policy")
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        pol = data.get("policy", {})
        pol["allow_apps"] = sorted(set(pol.get("allow_apps", [])) & ALLOW_APPS)
        pol["_quiet_now"] = bool(data.get("quiet_now"))
        return pol
    except Exception as exc:
        print(f"operator: policy fetch failed ({exc.__class__.__name__}); "
              "falling back to env allowlist, min saving $0")
        return {"allow_apps": sorted(ALLOW_APPS), "min_saving_month": 0.0,
                "quiet_hours_utc": None, "_quiet_now": False,
                "fingerprint": "env-fallback"}


def main() -> int:
    armed = "--armed" in sys.argv
    policy = fetch_policy()
    print(f"operator: policy [{policy.get('fingerprint')}] allowlist "
          f"{policy['allow_apps']} min saving "
          f"${policy.get('min_saving_month', 0)}/month quiet "
          f"{policy.get('quiet_hours_utc')} budget "
          f"${policy.get('budget_month', 0)}/month")
    if policy.get("_quiet_now"):
        print("operator: quiet hours in effect; not stopping anything.")
        return 0
    with urllib.request.urlopen(BRIEF_URL, timeout=30) as resp:
        brief = json.loads(resp.read().decode("utf-8"))
    idle = [x for x in brief.get("idle", [])
            if x["app"] in policy["allow_apps"]
            and (x.get("saves_month") or 0) >= policy.get("min_saving_month", 0)]
    print(f"elf brief {brief.get('at')} source={brief.get('source')}")
    if not idle:
        print("operator: no idle allowlisted machine requested. Nothing to do.")
        return 0
    for x in idle:
        print(f"operator: elf requests stop {x['app']}/{x['id']} "
              f"idle {x['idle_seconds']}s saves ${x['saves_month']}/month")
        if not armed:
            print("operator: dry-run, not stopping (pass --armed).")
            continue
        out = subprocess.run(
            [FLY, "machine", "stop", x["id"], "-a", x["app"]],
            capture_output=True, text=True, timeout=120)
        print("operator:", (out.stdout or out.stderr).strip())
        if out.returncode != 0:
            return out.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
