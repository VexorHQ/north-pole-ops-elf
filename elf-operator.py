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

BRIEF_URL = os.environ.get(
    "ELF_BRIEF_URL",
    "https://elf--hackmas--default--vexordev.sprites.app/api/brief")
ALLOW_APPS = {a.strip() for a in os.environ.get(
    "ELF_ALLOW_APPS", "vexor-elf-workshop").split(",") if a.strip()}
FLY = os.environ.get("FLY_BIN", os.path.expanduser("~/.local/bin/fly"))


def main() -> int:
    armed = "--armed" in sys.argv
    with urllib.request.urlopen(BRIEF_URL, timeout=30) as resp:
        brief = json.loads(resp.read().decode("utf-8"))
    idle = [x for x in brief.get("idle", []) if x["app"] in ALLOW_APPS]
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
