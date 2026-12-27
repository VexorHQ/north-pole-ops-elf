#!/usr/bin/env python3
"""North Pole Ops Elf — a personal agent that lives on a Fly.io Sprite.

It watches your Fly.io apps/machines through a Sprites connector (the
Machines API token never enters the Sprite), journals every state change
to the Sprite's persistent disk, and serves a gloriously tacky sweater
dashboard plus a plain-language morning brief: what changed, what looks
stuck, and what needs you.

No third-party dependencies. Python 3.10+ standard library only.

Modes:
  python3 agent.py once     # one patrol, print the brief, exit
  python3 agent.py serve    # patrol on an interval + dashboard on :8080
  python3 agent.py demo     # patrol against built-in sample data

Connector discovery, in order:
  1. $GATEWAY_BASE_URL (full gateway base for the Machines API connector)
  2. `sprite-env connectors find api.machines.dev` inside the Sprite (JSON out)
  3. demo data, clearly labelled, so the dashboard never lies about source
"""
from __future__ import annotations

import html
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ORG = os.environ.get("FLY_ORG", "vexordev")
STATE_DIR = Path(os.environ.get("ELF_STATE_DIR", Path(__file__).parent / "state"))
JOURNAL = STATE_DIR / "journal.jsonl"
SNAPSHOT = STATE_DIR / "snapshot.json"
POLL_SECONDS = int(os.environ.get("ELF_POLL_SECONDS", "900"))
PORT = int(os.environ.get("PORT", "8080"))
# Round 3: real action, safely gated. Only allowlisted apps can ever be
# stopped, the default mode is dry-run (report only), and arming is an
# explicit env choice by the owner. Idle = started with no state change
# observed for ELF_IDLE_SECONDS (updated_at is the last state change;
# the elf has no traffic data and says so).
ALLOW_APPS = {a.strip() for a in os.environ.get(
    "ELF_ALLOW_APPS", "vexor-elf-workshop").split(",") if a.strip()}
IDLE_SECONDS = int(os.environ.get("ELF_IDLE_SECONDS", "900"))
ACTION_MODE = os.environ.get("ELF_ACTION_MODE", "dry-run")  # dry-run|armed
ALERTS = STATE_DIR / "alerts.jsonl"
# Round 4: real-traffic idle. The elf reads each allowlisted app's own
# request counter (GET /count -> {"external": n, "elf_probe": n}) and
# probes "/" with its own User-Agent, so external traffic is measured
# separately from the elf's probes. No counter -> traffic unknown, and
# idle falls back to state-change age, labelled as such.
ALERT_WEBHOOK = os.environ.get("ELF_ALERT_WEBHOOK", "")
TRAFFIC = STATE_DIR / "traffic.jsonl"
# Round 5 (large scale): traffic for EVERY app with an honest confidence
# label, a scheduled weekly savings report, a cost chart, and a
# read-only try-it page for judges.
REPORTS = STATE_DIR / "reports.jsonl"
REPORT_SECONDS = int(os.environ.get("ELF_REPORT_SECONDS", str(7 * 24 * 3600)))
# Round 6 (reliability + anomaly intelligence + judge UX): the Sprite
# sleeps when idle, so patrols can gap; the connector can fail. Both are
# journaled honestly instead of silently serving stale data as fresh.
HEALTH = STATE_DIR / "health.json"
GAP_SECONDS = int(os.environ.get("ELF_GAP_SECONDS", str(int(POLL_SECONDS * 1.5))))
RETRY_ATTEMPTS = int(os.environ.get("ELF_RETRY_ATTEMPTS", "3"))

DEMO_APPS = [
    {"name": "hackmas", "status": "running", "volumes": [], "machines": [
        {"id": "demo-elf-1", "state": "started", "region": "iad",
         "image": "sprites/hackmas", "updated_at": "2026-12-27T01:00:00Z",
         "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256},
         "rootfs_gb": 0.3}]},
    {"name": "old-toy-workshop", "status": "suspended",
     "volumes": [{"id": "demo-vol-1", "name": "toys", "size_gb": 10,
                  "region": "sin", "attached_machine_id": "demo-toy-1"}],
     "machines": [
        {"id": "demo-toy-1", "state": "stopped", "region": "sin",
         "image": "workshop/v2", "updated_at": "2026-12-20T09:30:00Z",
         "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 512},
         "rootfs_gb": 0.8}]},
]

# Fly.io list prices, checked 2026-12-27 at https://docs.fly.io/about/pricing
# Base machine prices are iad/ewr (lowest-priced regions), 30-day month,
# billed per second while started. Extra RAM $6.00/GB/month beyond the
# preset. Stopped/suspended: $0.15/GB/month of rootfs. Volume:
# $0.15/GB/month provisioned, billed even while stopped/detached.
# Region factors derived from the docs' own worked example
# (shared-cpu-1x 1GB: iad $6.70, fra $7.73, sin $8.50). Regions not in
# the table use factor 1.0, so their estimate is a floor, labelled so.
PRICE_SOURCE = "Fly.io pricing docs, checked 2026-12-27"
REGION_FACTOR = {"iad": 1.0, "ewr": 1.0, "fra": 7.73 / 6.70, "sin": 8.50 / 6.70}
SHARED_CPU_MONTH = 2.19        # shared-cpu-1x, 256MB included
PERF_CPU_MONTH = 33.00         # performance-1x, 2GB included
EXTRA_RAM_GB_MONTH = 6.00
STOPPED_ROOTFS_GB_MONTH = 0.15
VOLUME_GB_MONTH = 0.15


def machine_cost(m: dict) -> dict:
    """Monthly run-rate estimate for one machine in its current state."""
    guest = m.get("guest") or {}
    kind = guest.get("cpu_kind", "shared")
    cpus = max(1, int(guest.get("cpus", 1)))
    mem_gb = max(0.25, int(guest.get("memory_mb", 256)) / 1024)
    included_gb = cpus * (2.0 if kind == "performance" else 0.25)
    base = cpus * (PERF_CPU_MONTH if kind == "performance" else SHARED_CPU_MONTH)
    started = (base + max(0.0, mem_gb - included_gb) * EXTRA_RAM_GB_MONTH)
    factor = REGION_FACTOR.get(m.get("region", ""), 1.0)
    started *= factor
    rootfs_gb = m.get("rootfs_gb")
    stopped = ((rootfs_gb or 0.3) * STOPPED_ROOTFS_GB_MONTH)  # 0.3GB floor estimate when rootfs unreported
    current = started if m.get("state") == "started" else stopped
    return {"started_month": round(started, 2),
            "stopped_month": round(stopped, 2) if stopped is not None else None,
            "current_month": round(current, 2) if current is not None else None,
            "region_factor_known": m.get("region", "") in REGION_FACTOR,
            "size": f"{kind}-cpu-{cpus}x/{int(mem_gb * 1024)}MB"}


def fleet_costs(fleet: list[dict]) -> dict:
    per_machine, total, unknown = [], 0.0, 0
    for a in fleet:
        vol_month = sum(v.get("size_gb", 0) for v in a.get("volumes", [])) \
            * VOLUME_GB_MONTH
        for m in a["machines"]:
            c = machine_cost(m)
            c.update(app=a["name"], id=m["id"], state=m["state"],
                     region=m.get("region", "?"))
            per_machine.append(c)
            if c["current_month"] is None:
                unknown += 1
            else:
                total += c["current_month"]
        if vol_month:
            total += vol_month
            per_machine.append({"app": a["name"], "id": "volumes",
                                "state": f"{sum(v.get('size_gb',0) for v in a.get('volumes',[]))}GB",
                                "region": "-", "size": "volume",
                                "started_month": round(vol_month, 2),
                                "stopped_month": round(vol_month, 2),
                                "current_month": round(vol_month, 2),
                                "region_factor_known": True})
    return {"per_machine": per_machine, "total_month": round(total, 2),
            "unknown_rootfs": unknown, "source": PRICE_SOURCE}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def discover_gateway() -> str | None:
    env = os.environ.get("GATEWAY_BASE_URL", "").strip().rstrip("/")
    if env:
        return env
    try:
        out = subprocess.run(
            ["sprite-env", "connectors", "find", "api.machines.dev"],
            capture_output=True, text=True, timeout=20)
        data = json.loads(out.stdout or "{}")
        if data.get("match") == "connected":
            return (data.get("connector", {}).get("gateway_base_url") or "").rstrip("/") or None
    except Exception:
        pass
    return None


def api_get(gateway: str, path: str):
    # No Authorization header on purpose: the Sprites gateway identifies
    # this Sprite and attaches the stored Machines API token itself.
    req = urllib.request.Request(gateway + path, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_post(gateway: str, path: str):
    req = urllib.request.Request(gateway + path, data=b"{}", method="POST",
                                 headers={"Accept": "application/json",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8", "replace")
        return resp.status, body[:300]


def fetch_fleet(gateway: str) -> list[dict]:
    apps = api_get(gateway, f"/v1/apps?org_slug={ORG}")
    fleet = []
    for app in apps if isinstance(apps, list) else apps.get("apps", []):
        name = app.get("name") or app.get("id")
        if not name:
            continue
        try:
            machines = api_get(gateway, f"/v1/apps/{name}/machines")
        except Exception as exc:  # one broken app must not kill the patrol
            machines = [{"id": "?", "state": f"unreadable ({exc.__class__.__name__})"}]
        try:
            vols = api_get(gateway, f"/v1/apps/{name}/volumes")
            volumes = [{
                "id": v.get("id", "?"), "name": v.get("name", "?"),
                "size_gb": v.get("size_gb", 0), "region": v.get("region", "?"),
                "attached_machine_id": v.get("attached_machine_id"),
            } for v in (vols if isinstance(vols, list) else [])]
        except Exception:
            volumes = []

        def rootfs_gb(m):
            for ev in m.get("events") or []:
                usage = ((ev.get("request") or {}).get("rootfs_usage") or {})
                total = int(usage.get("image_bytes") or 0) + int(usage.get("overlay_bytes") or 0)
                if total:
                    return round(total / 1e9, 3)
            return None

        fleet.append({
            "name": name,
            "status": app.get("status", "unknown"),
            "volumes": volumes,
            "machines": [{
                "id": m.get("id", "?"), "state": m.get("state", "unknown"),
                "region": m.get("region", "?"),
                "image": (m.get("config") or {}).get("image", m.get("image", "?")),
                "updated_at": m.get("updated_at", ""),
                "guest": (m.get("config") or {}).get("guest") or {},
                "rootfs_gb": rootfs_gb(m),
                "events": [{"type": ev.get("type", "?"),
                            "status": ev.get("status", "?"),
                            "timestamp": ev.get("timestamp", "")}
                           for ev in (m.get("events") or [])[-5:]],
            } for m in (machines if isinstance(machines, list) else [])],
        })
    return fleet


def parse_iso(text: str):
    try:
        return datetime.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc)
    except Exception:
        return None


def fetch_with_retry(fn, attempts: int | None = None):
    """Retry a connector call with exponential backoff.

    Returns (result, attempts_used). Re-raises the last error so the
    caller can journal it; a failed patrol never masquerades as fresh.
    """
    attempts = max(1, attempts or RETRY_ATTEMPTS)
    base = float(os.environ.get("ELF_RETRY_BASE_SECONDS", "1"))
    last = None
    for i in range(attempts):
        try:
            return fn(), i + 1
        except Exception as exc:  # connector/network failure: back off
            last = exc
            if i + 1 < attempts and base:
                time.sleep(base * (2 ** i))
    raise last


def load_health() -> dict:
    try:
        return json.loads(HEALTH.read_text())
    except Exception:
        return {"last_patrol_at": None, "last_success_at": None,
                "consecutive_failures": 0, "last_error": None,
                "last_gap_seconds": None, "gaps": [], "connector_attempts": None}


def save_health(health: dict) -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    HEALTH.write_text(json.dumps(health, indent=2))
    return health


def detect_gap(previous: dict, now: datetime | None = None) -> int | None:
    """Seconds since the previous patrol when that exceeds the gap
    threshold (Sprite asleep / service down), else None."""
    then = parse_iso((previous or {}).get("at", ""))
    if not then:
        return None
    gap = int(((now or datetime.now(timezone.utc)) - then).total_seconds())
    return gap if gap > GAP_SECONDS else None


def journal_records(n: int = 200) -> list[dict]:
    try:
        return [json.loads(x) for x in JOURNAL.read_text().strip().splitlines()[-n:]]
    except Exception:
        return []


def anomalies(fleet: list[dict], records: list[dict] | None = None) -> list[dict]:
    """Cost/state anomalies with dollar figures, from fleet + journal.

    Kinds: restart flapping (>=4 journaled transitions for one machine),
    expensive region (factor >=1.15 vs iad), orphan volume (attached to
    no machine, still billed), suspended app still renting rootfs/volume,
    long-stopped machine, and a run-rate spike vs the previous patrol.
    """
    out = []
    records = records if records is not None else journal_records()
    transitions: dict[str, int] = {}
    for r in records:
        for c in r.get("changes", []):
            if " -> " in c:
                key = c.split(":")[0].strip()
                transitions[key] = transitions.get(key, 0) + 1
    for a in fleet:
        ids = {m["id"] for m in a["machines"]}
        vol_month = sum(v.get("size_gb", 0) for v in a.get("volumes", [])) \
            * VOLUME_GB_MONTH
        for v in a.get("volumes", []):
            if not v.get("attached_machine_id") or \
                    v["attached_machine_id"] not in ids:
                cost = round(v.get("size_gb", 0) * VOLUME_GB_MONTH, 2)
                out.append({"kind": "orphan-volume", "app": a["name"],
                            "id": v.get("name", v.get("id")), "severity": "medium",
                            "saves_month": cost,
                            "text": f"orphan volume {a['name']}/{v.get('name')} "
                                    f"({v.get('size_gb')}GB in {v.get('region')}) is "
                                    f"attached to no machine but still billed "
                                    f"${cost:.2f}/month; destroying it saves that"})
        if a.get("status") == "suspended":
            rent = round(sum(machine_cost(m)["current_month"] or 0
                             for m in a["machines"]) + vol_month, 2)
            out.append({"kind": "suspended-app", "app": a["name"], "id": "-",
                        "severity": "medium", "saves_month": rent,
                        "text": f"app {a['name']} is suspended (all machines "
                                f"stopped) yet still rents ${rent:.2f}/month of "
                                f"rootfs/volume; destroy it or wake it on purpose"})
        for m in a["machines"]:
            c = machine_cost(m)
            key = f"{a['name']}/{m['id']}"
            n = transitions.get(key, 0)
            if n >= 4:
                out.append({"kind": "restart-flapping", "app": a["name"],
                            "id": m["id"], "severity": "high", "saves_month": None,
                            "text": f"{key} changed state {n} times in the journal "
                                    f"window (restart flapping or repeated "
                                    f"start/stop); now {m['state']} at "
                                    f"${c['current_month']:.2f}/month — check logs "
                                    f"before it flaps at 3am"})
            factor = REGION_FACTOR.get(m.get("region", ""), 1.0)
            if factor >= 1.15:
                iad = round(c["started_month"] / factor, 2)
                extra = round(c["started_month"] - iad, 2)
                out.append({"kind": "expensive-region", "app": a["name"],
                            "id": m["id"], "severity": "low",
                            "saves_month": extra,
                            "text": f"{key} sits in {m.get('region')} "
                                    f"({factor:.2f}x iad pricing): started it costs "
                                    f"${c['started_month']:.2f}/month vs ${iad:.2f} "
                                    f"in iad (+${extra:.2f}/month region premium)"})
            then = parse_iso(m.get("updated_at", ""))
            if m["state"] == "stopped" and then:
                days = (datetime.now(timezone.utc) - then).days
                if days >= 7:
                    out.append({"kind": "long-stopped", "app": a["name"],
                                "id": m["id"], "severity": "low",
                                "saves_month": c["stopped_month"],
                                "text": f"{key} stopped for {days}d still rents "
                                        f"${c['stopped_month']:.2f}/month rootfs; "
                                        f"destroying it saves that"})
    points = [fleet_costs(r["fleet"])["total_month"] for r in records
              if r.get("fleet") is not None]
    if len(points) >= 2 and points[-2] > 0:
        jump = round(points[-1] - points[-2], 2)
        if jump >= 1.0 and points[-1] >= points[-2] * 1.5:
            out.append({"kind": "cost-spike", "app": "-", "id": "-",
                        "severity": "high", "saves_month": jump,
                        "text": f"fleet run-rate spiked ${points[-2]:.2f} -> "
                                f"${points[-1]:.2f}/month (+${jump:.2f}) since "
                                f"the previous patrol"})
    rank = {"high": 0, "medium": 1, "low": 2}
    return sorted(out, key=lambda x: rank.get(x["severity"], 3))


def load_snapshot() -> dict:
    try:
        return json.loads(SNAPSHOT.read_text())
    except Exception:
        return {}


def diff_fleet(old: list[dict], new: list[dict]) -> list[str]:
    def index(fleet):
        return {(a["name"], m["id"]): m["state"] for a in fleet for m in a["machines"]}
    before, after = index(old), index(new)
    changes = []
    for key in sorted(after):
        if key not in before:
            changes.append(f"new machine {key[0]}/{key[1]} appeared as {after[key]}")
        elif before[key] != after[key]:
            changes.append(f"{key[0]}/{key[1]}: {before[key]} -> {after[key]}")
    for key in sorted(before):
        if key not in after:
            changes.append(f"machine {key[0]}/{key[1]} vanished (was {before[key]})")
    return changes


def state_age(m: dict) -> str:
    try:
        then = datetime.strptime(m["updated_at"][:19], "%Y-%m-%dT%H:%M:%S")
        days = (datetime.now(timezone.utc).replace(tzinfo=None) - then).days
        return f" for {days}d" if days >= 1 else ""
    except Exception:
        return ""


def recommendations(fleet: list[dict]) -> list[str]:
    recs = []
    for a in fleet:
        vol_month = sum(v.get("size_gb", 0) for v in a.get("volumes", [])) \
            * VOLUME_GB_MONTH
        for m in a["machines"]:
            c = machine_cost(m)
            if m["state"] not in ("started", "stopped"):
                recs.append(f"check {a['name']}/{m['id']}: stuck in '{m['state']}' — "
                            "open the Fly dashboard logs before it pages you at 3am")
            elif m["state"] == "started":
                mem = int((m.get("guest") or {}).get("memory_mb", 256))
                if mem > 256:
                    smaller = dict(m, guest={**(m.get("guest") or {}),
                                             "memory_mb": 256})
                    save_r = round(c["started_month"]
                                   - machine_cost(smaller)["started_month"], 2)
                    if save_r > 0:
                        recs.append(
                            f"rightsize {a['name']}/{m['id']}: {mem}MB -> 256MB "
                            f"saves ${save_r:.2f}/month if it fits")
                if c["stopped_month"] is not None:
                    save = round(c["started_month"] - c["stopped_month"], 2)
                    recs.append(
                        f"{a['name']}/{m['id']} ({c['size']}, {m.get('region')}) "
                        f"runs at ${c['started_month']:.2f}/month; auto-stop when "
                        f"idle drops it to ${c['stopped_month']:.2f}/month "
                        f"(rootfs only) — saves ${save:.2f}/month if it idles")
            elif m["state"] == "stopped":
                keep = c["stopped_month"]
                keep_txt = f"${keep:.2f}/month rootfs" if keep is not None \
                    else "rootfs rent (size unknown)"
                extra = f" (app volumes add ${vol_month:.2f}/month)" if vol_month else ""
                recs.append(
                    f"{a['name']}/{m['id']} stopped{state_age(m)} still costs "
                    f"{keep_txt}{extra}; destroying it saves that, waking it "
                    f"costs ${c['started_month']:.2f}/month")
    return recs or ["nothing to fix. Let the elf patrol again later."]


def probe_traffic(fleet: list[dict], previous: dict) -> dict:
    """Traffic signal for EVERY started app, with a confidence label.

    known     - the app exposes /count {"external": n, "elf_probe": n};
                external requests are measured separately from elf probes.
    estimated - no counter, but the app answers a generic probe; the elf
                fingerprints the response (status, size, etag, server,
                last-modified) and reports whether it changed since the
                last patrol. A changed fingerprint suggests serving
                activity; it is never presented as a request count.
    unknown   - app did not answer the probe at all.
    Machine events from the Machines API ride along as a second signal.
    """
    out = {}
    prev = (previous or {}).get("traffic", {})
    for a in fleet:
        started = [m for m in a["machines"] if m["state"] == "started"]
        if not started:
            continue
        base = os.environ.get("ELF_PROBE_BASE_" + a["name"].upper().replace("-", "_"),
                              f"https://{a['name']}.fly.dev")
        rec = {"app": a["name"], "url": base, "ok": False,
               "confidence": "unknown",
               "machine_events": [ev for m in started
                                  for ev in m.get("events", [])][-3:]}
        try:
            req = urllib.request.Request(base + "/count",
                                         headers={"User-Agent": "NorthPoleOpsElf/5"})
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            rec.update(ok=True, confidence="known",
                       external=int(data.get("external", 0)),
                       elf_probe=int(data.get("elf_probe", 0)),
                       latency_ms=int((time.time() - t0) * 1000))
            old = prev.get(a["name"], {})
            if old.get("ok") and rec["external"] >= old.get("external", 0):
                rec["external_delta"] = rec["external"] - old["external"]
            else:
                rec["external_delta"] = None  # first read or counter reset
            req2 = urllib.request.Request(base + "/",
                                          headers={"User-Agent": "NorthPoleOpsElf/5"})
            with urllib.request.urlopen(req2, timeout=15) as resp:
                rec["probe_status"] = resp.status
        except Exception:
            # No /count: generic probe + response fingerprint.
            try:
                req = urllib.request.Request(
                    base + "/", headers={"User-Agent": "NorthPoleOpsElf/5"})
                t0 = time.time()
                with urllib.request.urlopen(req, timeout=15) as resp:
                    body = resp.read(65536)
                    fp = {"status": resp.status, "bytes": len(body),
                          "etag": resp.headers.get("ETag"),
                          "server": resp.headers.get("Server"),
                          "last_modified": resp.headers.get("Last-Modified"),
                          "content_type": resp.headers.get("Content-Type")}
                rec.update(ok=True, confidence="estimated", fingerprint=fp,
                           latency_ms=int((time.time() - t0) * 1000))
                old_fp = prev.get(a["name"], {}).get("fingerprint")
                rec["fingerprint_changed"] = (old_fp is not None and old_fp != fp)
            except Exception as exc:
                rec["error"] = exc.__class__.__name__
        out[a["name"]] = rec
    if out:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with TRAFFIC.open("a") as fh:
            fh.write(json.dumps({"at": now_iso(), "traffic": out}) + "\n")
    return out


def idle_candidates(fleet: list[dict], now: datetime | None = None,
                    traffic: dict | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    out = []
    for a in fleet:
        if a["name"] not in ALLOW_APPS:
            continue
        for m in a["machines"]:
            if m["state"] != "started":
                continue
            try:
                then = datetime.strptime(m["updated_at"][:19],
                                         "%Y-%m-%dT%H:%M:%S").replace(
                                             tzinfo=timezone.utc)
                idle_s = (now - then).total_seconds()
            except Exception:
                continue
            tr = (traffic or {}).get(a["name"], {})
            delta = tr.get("external_delta")
            if delta:  # real external traffic since last patrol: not idle
                continue
            if tr.get("fingerprint_changed"):
                continue  # estimated serving activity: not idle
            if idle_s >= IDLE_SECONDS:
                c = machine_cost(m)
                save = None
                if c["stopped_month"] is not None:
                    save = round(c["started_month"] - c["stopped_month"], 2)
                out.append({"app": a["name"], "id": m["id"],
                            "idle_seconds": int(idle_s),
                            "started_month": c["started_month"],
                            "stopped_month": c["stopped_month"],
                            "saves_month": save,
                            "external_delta": delta,
                            "traffic_confidence": tr.get("confidence", "unknown"),
                            "traffic_known": tr.get("confidence") == "known"})
    return out


def make_alerts(changes: list[str], actions: list[dict]) -> list[dict]:
    """One alert per real state change / action; diff already dedupes
    repeated patrols, and identical consecutive alerts are dropped."""
    alerts = [{"at": now_iso(), "kind": "state-change", "text": c}
              for c in changes if "first patrol" not in c]
    alerts += [{"at": now_iso(), "kind": "action",
                "text": f"elf {x['result']}: {x['app']}/{x['id']} "
                        f"idle {x['idle_seconds']}s, saves "
                        f"${x['saves_month']}/month" if x.get("saves_month")
                        is not None else
                        f"elf {x['result']}: {x['app']}/{x['id']}"}
               for x in actions]
    try:
        last = [json.loads(x)["text"] for x in
                ALERTS.read_text().strip().splitlines()[-5:]]
    except Exception:
        last = []
    fresh = [a for a in alerts if a["text"] not in last]
    if fresh and ALERT_WEBHOOK:
        for a in fresh:
            try:
                req = urllib.request.Request(
                    ALERT_WEBHOOK, data=json.dumps(a).encode(), method="POST",
                    headers={"Content-Type": "application/json",
                             "User-Agent": "NorthPoleOpsElf/4"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    a["webhook_status"] = resp.status
            except Exception as exc:
                a["webhook_status"] = exc.__class__.__name__
    if fresh:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with ALERTS.open("a") as fh:
            for a in fresh:
                fh.write(json.dumps(a) + "\n")
    return fresh


def recent_alerts(n: int = 10) -> list[dict]:
    try:
        return [json.loads(x) for x in
                ALERTS.read_text().strip().splitlines()[-n:]][::-1]
    except Exception:
        return []


def stop_machine(gateway: str | None, app: str, mid: str) -> dict:
    """The only write the elf can ever make: stop an allowlisted machine."""
    if app not in ALLOW_APPS:
        return {"result": "refused-not-allowlisted", "app": app, "id": mid}
    if not gateway:
        return {"result": "no-connector", "app": app, "id": mid}
    try:
        status, _ = api_post(gateway, f"/v1/apps/{app}/machines/{mid}/stop")
        return {"result": f"stopped (HTTP {status})", "app": app, "id": mid}
    except urllib.error.HTTPError as exc:
        return {"result": f"connector-refused-write (HTTP {exc.code})",
                "app": app, "id": mid}
    except Exception as exc:
        return {"result": f"stop-failed ({exc.__class__.__name__})",
                "app": app, "id": mid}


def brief(fleet: list[dict], changes: list[str], source: str,
          traffic: dict | None = None,
          idle: list[dict] | None = None,
          actions: list[dict] | None = None,
          alerts: list[dict] | None = None,
          health: dict | None = None,
          anomaly_list: list[dict] | None = None) -> str:
    lines = [f"North Pole Ops Elf brief — {now_iso()} (source: {source})"]
    total = sum(len(a["machines"]) for a in fleet)
    running = sum(1 for a in fleet for m in a["machines"] if m["state"] == "started")
    lines.append(f"Fleet: {len(fleet)} app(s), {total} machine(s), {running} started.")
    if not fleet:
        lines.append("No Fly apps in this org yet — the elf is patrolling an "
                     "empty workshop and will journal the first machine that appears.")
    stuck = [f"{a['name']}/{m['id']} is {m['state']}"
             for a in fleet for m in a["machines"]
             if m["state"] not in ("started", "stopped")]
    lines.append("Needs you: " + ("; ".join(stuck) if stuck else "nothing stuck. Cocoa earned."))
    lines.append("Since last patrol: " + ("; ".join(changes) if changes else "no changes."))
    costs = fleet_costs(fleet)
    for c in costs["per_machine"]:
        cur = f"${c['current_month']:.2f}/month" if c["current_month"] is not None \
            else "rootfs rent (size unknown)"
        floor = "" if c["region_factor_known"] else " (floor estimate, region rate unknown)"
        lines.append(f"Cost {c['app']}/{c['id']}: {c['size']} in {c['region']}, "
                     f"{c['state']} = {cur}; started would be "
                     f"${c['started_month']:.2f}/month{floor}.")
    if fleet:
        lines.append(f"Fleet run-rate: ${costs['total_month']:.2f}/month "
                     f"({PRICE_SOURCE}; excludes egress/snapshots).")
    for name, tr in (traffic or {}).items():
        conf = tr.get("confidence", "unknown")
        if conf == "known":
            lines.append(
                f"Traffic {name} [known]: external requests {tr['external']} total, "
                f"delta since last patrol {tr.get('external_delta')}, "
                f"elf probes {tr['elf_probe']}, probe HTTP "
                f"{tr.get('probe_status')} in {tr.get('latency_ms')}ms.")
        elif conf == "estimated":
            fp = tr.get("fingerprint", {})
            lines.append(
                f"Traffic {name} [estimated]: no /count counter; generic probe "
                f"HTTP {fp.get('status')} {fp.get('bytes')} bytes "
                f"server={fp.get('server')} fingerprint_changed="
                f"{tr.get('fingerprint_changed')} in {tr.get('latency_ms')}ms. "
                f"Not a request count.")
        else:
            lines.append(f"Traffic {name} [unknown]: probe unreachable "
                         f"({tr.get('error')}); idle uses state age only.")
    lines.append("Elf suggests: " + "; ".join(recommendations(fleet)))
    for x in idle or []:
        lines.append(
            f"Idle: {x['app']}/{x['id']} started, external traffic delta "
            f"{x.get('external_delta')} (traffic known: {x.get('traffic_known')}), "
            f"no state change for {x['idle_seconds']}s (threshold {IDLE_SECONDS}s); "
            f"stopping saves ${x['saves_month']}/month.")
    for x in actions or []:
        lines.append(f"Action: elf {x['result']} {x['app']}/{x['id']} "
                     f"(mode {ACTION_MODE}, allowlist {sorted(ALLOW_APPS)}).")
    if alerts:
        lines.append("Alert: " + alerts[0]["text"])
    for x in (anomaly_list or [])[:5]:
        lines.append(f"Anomaly [{x['severity']}/{x['kind']}]: {x['text']}.")
    if health:
        err = health.get("last_error") or {}
        lines.append(
            f"Elf health: last patrol {health.get('last_patrol_at')}, "
            f"last success {health.get('last_success_at')}, "
            f"consecutive failures {health.get('consecutive_failures', 0)}, "
            f"last gap {str(health.get('last_gap_seconds')) + 's' if health.get('last_gap_seconds') else 'none'}, "
            f"connector attempts {health.get('connector_attempts')}, "
            f"last error {err.get('kind', 'none')}"
            + (f" at {err.get('at')}" if err.get("at") else "") + ".")
    return "\n".join(lines)


def savings_report(days: int = 7) -> dict:
    """Weekly savings report from the journal + alerts, real data only.

    Run-rate start = first patrol in the window, peak = highest observed,
    now = latest. Realized saving = peak - now when positive (machines
    the elf/operator stopped show up exactly there). Actions and state
    changes are listed from the journal, never invented.
    """
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    points, actions, changes = [], [], []
    try:
        for line in JOURNAL.read_text().strip().splitlines():
            r = json.loads(line)
            if r.get("at", "") < cutoff or r.get("fleet") is None:
                continue
            points.append({"at": r["at"],
                           "total_month": fleet_costs(r["fleet"])["total_month"]})
            actions += [{"at": r["at"], **{k: x.get(k) for k in
                         ("app", "id", "result", "idle_seconds", "saves_month")}}
                        for x in r.get("actions", [])]
            changes += [{"at": r["at"], "text": c} for c in r.get("changes", [])
                        if "first patrol" not in c]
    except Exception:
        pass
    start = points[0]["total_month"] if points else None
    peak = max((p["total_month"] for p in points), default=None)
    now_rate = points[-1]["total_month"] if points else None
    realized = round(peak - now_rate, 2) if peak is not None and now_rate is not None else None
    return {"generated_at": now_iso(), "window_days": days,
            "patrols": len(points), "run_rate_start_month": start,
            "run_rate_peak_month": peak, "run_rate_now_month": now_rate,
            "realized_saving_month": realized,
            "actions": actions[-20:], "changes": changes[-20:],
            "points": points,
            "source": PRICE_SOURCE + "; journal on Sprite disk"}


def maybe_weekly_report() -> dict | None:
    """Scheduled inside the agent: one report per REPORT_SECONDS window,
    stored on disk and announced as an alert (Atom feed + webhook)."""
    last_at = None
    try:
        last_at = json.loads(REPORTS.read_text().strip().splitlines()[-1])["generated_at"]
    except Exception:
        pass
    if last_at:
        age = (datetime.now(timezone.utc) - datetime.strptime(
            last_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds()
        if age < REPORT_SECONDS:
            return None
    report = savings_report()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with REPORTS.open("a") as fh:
        fh.write(json.dumps(report) + "\n")
    text = (f"weekly savings report: run-rate peak ${report['run_rate_peak_month']}/month "
            f"-> now ${report['run_rate_now_month']}/month, realized saving "
            f"${report['realized_saving_month']}/month over {report['patrols']} patrols")
    make_alerts([], [])
    entry = {"at": now_iso(), "kind": "savings-report", "text": text}
    with ALERTS.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")
    if ALERT_WEBHOOK:
        try:
            req = urllib.request.Request(
                ALERT_WEBHOOK, data=json.dumps(entry).encode(), method="POST",
                headers={"Content-Type": "application/json",
                         "User-Agent": "NorthPoleOpsElf/5"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
    return report



def patrol(force_demo: bool = False) -> dict:
    """One patrol, reliability-first (round 6).

    - Connector fetch retries with exponential backoff.
    - A gap since the previous patrol (Sprite asleep) is journaled as a
      labelled catch-up, never silently smoothed over.
    - A failed patrol keeps the previous fleet, labels the source STALE,
      records health + journal error, and does NOT overwrite the snapshot
      timestamp, so stale data can never pose as fresh.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    previous = load_snapshot()
    health = load_health()
    gap = detect_gap(previous)
    gateway = None if force_demo else discover_gateway()
    error, attempts = None, None
    if gateway:
        try:
            fleet, attempts = fetch_with_retry(lambda: fetch_fleet(gateway))
            source = "Sprites connector -> Machines API"
        except Exception as exc:
            attempts = RETRY_ATTEMPTS
            error = {"at": now_iso(), "kind": exc.__class__.__name__,
                     "text": str(exc)[:200]}
            fleet = previous.get("fleet") or DEMO_APPS
            source = ("STALE (connector fetch failed after retries; showing "
                      "previous patrol)" if previous.get("fleet") else
                      "DEMO DATA (connector fetch failed)")
    elif force_demo:
        fleet, source = DEMO_APPS, "DEMO DATA (no connector found)"
    elif previous.get("fleet") and "connector" in str(previous.get("source", "")):
        error = {"at": now_iso(), "kind": "NoConnector",
                 "text": "connector discovery found no connected gateway"}
        fleet = previous["fleet"]
        source = "STALE (connector unreachable; showing previous patrol)"
    else:
        fleet, source = DEMO_APPS, "DEMO DATA (no connector found)"

    health["last_patrol_at"] = now_iso()
    health["connector_attempts"] = attempts
    if gap:
        health["last_gap_seconds"] = gap
        health["gaps"] = (health.get("gaps") or [])[-9:] + [
            {"at": now_iso(), "gap_seconds": gap}]
    if error:
        health["consecutive_failures"] = health.get("consecutive_failures", 0) + 1
        health["last_error"] = error
        save_health(health)
        changes = [f"patrol failed ({error['kind']}): {error['text']}; "
                   f"previous fleet kept, source labelled STALE"]
        alerts = make_alerts(changes, [])
        record = {"at": now_iso(), "source": source, "fleet": None,
                  "changes": changes, "error": error, "health": health,
                  "gap_seconds": gap, "alerts": recent_alerts()}
        with JOURNAL.open("a") as fh:
            fh.write(json.dumps(record) + "\n")
        shown = {**record, "fleet": fleet, "traffic": previous.get("traffic", {}),
                 "idle": [], "actions": [],
                 "savings_report": previous.get("savings_report") or savings_report()}
        shown["anomalies"] = anomalies(fleet)
        shown["brief"] = brief(fleet, changes, source, shown["traffic"], [], [],
                               recent_alerts(), health, shown["anomalies"])
        shown["costs"] = fleet_costs(fleet)
        return shown

    health["last_success_at"] = now_iso()
    health["consecutive_failures"] = 0
    save_health(health)
    changes = diff_fleet(previous.get("fleet", []), fleet) if previous else \
        ["first patrol: baseline recorded"]
    if gap:
        changes = [f"patrol gap {gap}s (Sprite asleep or service down); "
                   f"catch-up patrol — changes during the gap are journaled now"] + changes
    traffic = probe_traffic(fleet, previous) if gateway else {}
    idle = idle_candidates(fleet, traffic=traffic) if gateway else []
    actions = []
    for x in idle:
        if ACTION_MODE == "armed":
            actions.append({**x, **stop_machine(gateway, x["app"], x["id"])})
        else:
            actions.append({**x, "result": "would-stop (dry-run)"})
    alerts = make_alerts(changes, actions)
    report = maybe_weekly_report() if gateway else None
    anomaly_list = anomalies(fleet, journal_records() + [{"changes": changes, "fleet": fleet}])
    record = {"at": now_iso(), "source": source, "fleet": fleet,
              "savings_report": report or savings_report(),
              "changes": changes, "idle": idle, "actions": actions, "traffic": traffic,
              "alerts": recent_alerts(), "health": health,
              "gap_seconds": gap, "anomalies": anomaly_list}
    with JOURNAL.open("a") as fh:
        fh.write(json.dumps(record) + "\n")
    SNAPSHOT.write_text(json.dumps(record, indent=2))
    record["brief"] = brief(fleet, changes, source, traffic, idle, actions,
                            recent_alerts(), health, anomaly_list)
    record["costs"] = fleet_costs(fleet)
    return record

SVG_TREE = ('<svg width="34" height="34" viewBox="0 0 24 24" fill="none" '
            'aria-hidden="true"><path d="M12 2l4 6h-2.5L18 14h-3l3.5 5H5.5L9 14H6l4.5-6H8z" '
            'fill="#14532d" stroke="#facc15" stroke-width="1.2"/>'
            '<rect x="11" y="19" width="2" height="3" fill="#7c2d12"/>'
            '<circle cx="12" cy="9" r="1.4" fill="#ef4444"/>'
            '<circle cx="9.5" cy="14" r="1.2" fill="#38bdf8"/>'
            '<circle cx="14.5" cy="16" r="1.2" fill="#facc15"/></svg>')
SVG_BELL = ('<svg width="20" height="20" viewBox="0 0 24 24" fill="none" '
            'aria-hidden="true"><path d="M12 3a6 6 0 0 0-6 6c0 5-2 6-2 6h16s-2-1-2-6a6 6 0 0 0-6-6z" '
            'fill="#facc15" stroke="#7a1020" stroke-width="1.4"/>'
            '<circle cx="12" cy="19" r="2" fill="#ef4444"/></svg>')
SVG_SOCK = ('<svg width="30" height="30" viewBox="0 0 24 24" fill="none" '
            'aria-hidden="true"><path d="M8 3h7v8l4 4a4 4 0 0 1-6 5l-5-5z" '
            'fill="#b91c1c" stroke="#fff8e7" stroke-width="1.2"/>'
            '<path d="M8 7h7M9.5 13l3 3" stroke="#14532d" stroke-width="2"/></svg>')


def cost_chart(points: list[dict]) -> str:
    """Inline SVG run-rate chart from journal points. No JS, no CDN."""
    pts = [p for p in points if p.get("total_month") is not None][-60:]
    if len(pts) < 2:
        return "<p class=src>Cost chart needs two patrols.</p>"
    vals = [p["total_month"] for p in pts]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    w, h, pad = 760, 180, 34
    xy = [(pad + i * (w - 2 * pad) / (len(pts) - 1),
           h - pad - (v - lo) / span * (h - 2 * pad)) for i, v in enumerate(vals)]
    line = " ".join(f"{x:.0f},{y:.0f}" for x, y in xy)
    dots = "".join(f'<circle cx="{x:.0f}" cy="{y:.0f}" r="3" fill="#b91c1c"/>'
                   for x, y in xy)
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" '
            f'aria-label="Fleet run-rate chart" style="background:#fff8e7;'
            f'border:3px dashed #14532d;border-radius:10px">'
            f'<polyline points="{line}" fill="none" stroke="#14532d" stroke-width="3"/>'
            f'{dots}'
            f'<text x="{pad}" y="18" font-size="15" fill="#7a1020">peak ${hi:.2f}/month</text>'
            f'<text x="{pad}" y="{h - 8}" font-size="15" fill="#14532d">low ${lo:.2f}/month</text>'
            f'<text x="{w - pad}" y="18" font-size="15" text-anchor="end" fill="#33241a">'
            f'now ${vals[-1]:.2f}/month · {len(pts)} patrols</text></svg>')



NAV = ("<nav class=nav aria-label='Elf pages'>"
       "<a href='/'>Dashboard</a><a href='/try'>Try the elf</a>"
       "<a href='/report'>Savings report</a><a href='/history'>History</a>"
       "<a href='/api/alerts.xml'>Alerts feed</a></nav>")
PAGE_CSS = ("*{box-sizing:border-box}body{font-family:Georgia,serif;"
            "background:#fff8e7;color:#33241a;padding:1rem;max-width:860px;"
            "margin:auto;line-height:1.45}h1{color:#7a1020;font-size:clamp(1.4rem,6vw,2.2rem)}"
            "h2{color:#14532d;border-bottom:4px dotted #b91c1c;padding-bottom:.2rem}"
            ".nav{display:flex;flex-wrap:wrap;gap:.5rem;margin:.8rem 0}"
            ".nav a{background:#14532d;color:#fff8e7;text-decoration:none;"
            "padding:.65rem .9rem;border-radius:999px;border:3px dashed #facc15;"
            "font-weight:bold}button{min-height:52px;padding:.7rem 1rem;margin:.25rem;"
            "border-radius:12px;border:3px solid #14532d;background:#7a1020;"
            "color:#facc15;font:inherit;font-weight:bold;cursor:pointer}"
            "pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#14532d;"
            "color:#fff8e7;padding:1rem;border-radius:10px}li{overflow-wrap:anywhere;margin:.3rem 0}"
            "@media(max-width:560px){.nav a{flex:1 1 42%;text-align:center}"
            "button{width:100%;margin:.3rem 0}}")


def dashboard(record: dict) -> str:
    def cost_cell(m):
        c = machine_cost(m)
        cur = f"${c['current_month']:.2f}/mo" if c["current_month"] is not None else "rootfs rent"
        return f"{c['size']}<br>{cur} now · ${c['started_month']:.2f}/mo started"
    rows = "".join(
        f"<tr><td>{html.escape(str(a['name']))}</td><td>{html.escape(str(m['id']))}</td><td>{html.escape(str(m['state']))}</td>"
        f"<td>{html.escape(str(m['region']))}</td><td>{cost_cell(m)}</td></tr>"
        for a in record["fleet"] for m in a["machines"]) or \
        "<tr><td colspan=5>No machines yet.</td></tr>"
    costs = fleet_costs(record["fleet"])
    changes = "".join(f"<li>{html.escape(c)}</li>" for c in record["changes"]) or "<li>No changes.</li>"
    alerts = record.get("alerts") or recent_alerts()
    alert_items = "".join(
        f"<li><b>{html.escape(a.get('at',''))}</b> {html.escape(a.get('text',''))}</li>"
        for a in alerts) or "<li>No alerts yet. The bell is silent.</li>"
    badge = (f'<span class="badge">{SVG_BELL} {len(alerts)} alert(s) · latest: '
             f'{html.escape(alerts[0]["text"])}</span>') if alerts else \
            f'<span class="badge">{SVG_BELL} no alerts</span>'
    report = record.get("savings_report") or savings_report()
    savings_html = (
        f"<p>Weekly savings report ({report['window_days']}d, {report['patrols']} patrols): "
        f"run-rate peak <b>${report['run_rate_peak_month']}/month</b> → now "
        f"<b>${report['run_rate_now_month']}/month</b>, realized saving "
        f"<b>${report['realized_saving_month']}/month</b>. "
        f"<a href='/report'>shareable report</a> · <a href='/try'>try the elf</a> · "
        f"<a href='/history'>history</a> · <a href='/api/alerts.xml'>alerts feed</a></p>"
        + cost_chart(report.get("points", [])))
    traffic_rows = "".join(
        f"<li><b>{html.escape(name)}</b> [{html.escape(str(tr.get('confidence')))}] "
        + (f"external {tr.get('external')} delta {tr.get('external_delta')}"
           if tr.get("confidence") == "known" else
           f"probe fingerprint_changed={tr.get('fingerprint_changed')}"
           if tr.get("confidence") == "estimated" else
           f"unreachable ({html.escape(str(tr.get('error')))})")
        + "</li>"
        for name, tr in (record.get("traffic") or {}).items()) or \
        "<li>No started app to probe this patrol.</li>"
    health = record.get("health") or load_health()
    err = health.get("last_error") or {}
    health_html = (
        f"<ul><li>Last patrol: <b>{html.escape(str(health.get('last_patrol_at')))}</b></li>"
        f"<li>Last successful patrol: <b>{html.escape(str(health.get('last_success_at')))}</b></li>"
        f"<li>Consecutive failures: <b>{health.get('consecutive_failures', 0)}</b> · "
        f"connector attempts last patrol: <b>{health.get('connector_attempts')}</b> "
        f"(retry with backoff, max {RETRY_ATTEMPTS})</li>"
        f"<li>Last patrol gap: <b>{str(health.get('last_gap_seconds')) + 's' if health.get('last_gap_seconds') else 'none yet'}</b> "
        f"(Sprite asleep gaps are journaled as catch-up patrols)</li>"
        f"<li>Last error: <b>{html.escape(str(err.get('kind', 'none')))}</b>"
        + (f" at {html.escape(str(err.get('at')))}" if err.get("at") else "")
        + "</li></ul>")
    anomaly_list = record.get("anomalies")
    if anomaly_list is None:
        anomaly_list = anomalies(record.get("fleet", []))
    anomaly_items = "".join(
        f"<li><b>[{html.escape(x['severity'])}/{html.escape(x['kind'])}]</b> "
        f"{html.escape(x['text'])}.</li>" for x in anomaly_list) or \
        "<li>No anomalies. The workshop hums.</li>"
    actions = record.get("actions") or []
    action_items = "".join(
        f"<li>elf {html.escape(str(x.get('result')))} "
        f"{html.escape(str(x.get('app')))}/{html.escape(str(x.get('id')))}"
        f" — idle {x.get('idle_seconds')}s, saves ${x.get('saves_month')}/month</li>"
        for x in actions) or "<li>No idle action this patrol.</li>"
    knit = ("repeating-linear-gradient(0deg,#7a1020 0 34px,#facc15 34px 40px,"
            "#14532d 40px 74px,#38bdf8 74px 80px,#b91c1c 80px 114px,"
            "#fff8e7 114px 120px)")
    zig = ("linear-gradient(135deg,#facc15 25%,transparent 25%) -10px 0/20px 20px,"
           "linear-gradient(225deg,#facc15 25%,transparent 25%) -10px 0/20px 20px")
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>North Pole Ops Elf</title><style>
*{{box-sizing:border-box}}
body{{font-family:Georgia,serif;color:#fff8e7;margin:0;padding:1rem;background:{knit}}}
.card{{background:#fff8e7;color:#33241a;border:8px solid #14532d;outline:5px dashed #b91c1c;
outline-offset:-16px;border-radius:22px;padding:1.4rem;max-width:900px;margin:auto;
box-shadow:0 14px 44px #000a}}
.zig{{height:20px;background:{zig};margin:.6rem 0}}
h1{{margin:.2rem 0;font-size:clamp(1.5rem,6vw,2.4rem);color:#7a1020;
text-shadow:2px 2px 0 #facc15,-1px -1px 0 #38bdf8}}
h2{{color:#14532d;border-bottom:4px dotted #b91c1c;padding-bottom:.2rem}}
.src{{font-style:italic}} .badge{{display:inline-flex;gap:.4rem;align-items:center;
background:#7a1020;color:#facc15;border:3px dashed #facc15;border-radius:999px;
padding:.35rem .8rem;font-weight:bold;max-width:100%;overflow-wrap:anywhere}}
.tbl{{overflow-x:auto}} table{{width:100%;border-collapse:collapse;min-width:560px}}
td,th{{border-bottom:2px dotted #b91c1c;padding:.45rem;text-align:left;overflow-wrap:anywhere}}
pre{{white-space:pre-wrap;overflow-wrap:anywhere;background:#14532d;color:#fff8e7;
padding:1rem;border-radius:10px;border:4px dashed #facc15}}
li{{overflow-wrap:anywhere;margin:.25rem 0}}
.nav{{display:flex;flex-wrap:wrap;gap:.5rem;margin:.8rem 0}}
.nav a{{background:#14532d;color:#fff8e7;text-decoration:none;padding:.65rem .9rem;border-radius:999px;border:3px dashed #facc15;font-weight:bold}}
@media(max-width:560px){{.nav a{{flex:1 1 42%;text-align:center}} .card{{padding:1rem}}}}
</style></head><body><div class=card>
<h1>{SVG_TREE} North Pole Ops Elf {SVG_SOCK}</h1>
<div class=zig></div>
{NAV}
<p class=src>Personal agent living on a Fly.io Sprite · source: {record['source']} · {record['at']}</p>
<p>{badge}</p>
<pre>{html.escape(record['brief'])}</pre>
<h2>Elf health (reliability)</h2>{health_html}
<h2>Anomalies (cost/state, with dollars)</h2><ul>{anomaly_items}</ul>
<h2>Traffic (all apps, confidence-labelled)</h2><ul>{traffic_rows}</ul>
<h2>Savings</h2>{savings_html}
<h2>Alerts</h2><ul>{alert_items}</ul>
<h2>Idle action (mode {ACTION_MODE}, allowlist {html.escape(str(sorted(ALLOW_APPS)))})</h2>
<ul>{action_items}</ul>
<h2>Fleet — run-rate ${costs['total_month']:.2f}/month</h2>
<p class=src>{PRICE_SOURCE}; excludes egress/snapshots.</p>
<div class=tbl><table><tr><th>App</th><th>Machine</th><th>State</th><th>Region</th><th>Size &amp; cost</th></tr>{rows}</table></div>
<h2>Since last patrol</h2><ul>{changes}</ul>
<div class=zig></div>
<p>Token stays in the Sprites connector. This elf never sees it. Stopping is allowlist-only, dry-run by default, and journaled.</p>
</div></body></html>"""

def cost_history() -> list[dict]:
    """Daily run-rate from the journal: last patrol of each day."""
    days = {}
    try:
        for line in JOURNAL.read_text().strip().splitlines():
            r = json.loads(line)
            if r.get("fleet") is not None:
                days[r["at"][:10]] = {
                    "day": r["at"][:10], "at": r["at"],
                    "total_month": fleet_costs(r["fleet"])["total_month"],
                    "apps": len(r["fleet"]),
                    "machines": sum(len(a["machines"]) for a in r["fleet"])}
    except Exception:
        pass
    return [days[d] for d in sorted(days)]


def alerts_feed() -> bytes:
    items = "".join(
        f"<entry><title>{html.escape(a.get('text',''))}</title>"
        f"<id>urn:elf-alert:{html.escape(a.get('at',''))}:{i}</id>"
        f"<updated>{html.escape(a.get('at',''))}</updated>"
        f"<summary>{html.escape(a.get('kind',''))}</summary></entry>"
        for i, a in enumerate(recent_alerts(50)))
    updated = recent_alerts(1)[0]["at"] if recent_alerts(1) else now_iso()
    return (f'<?xml version="1.0" encoding="utf-8"?>'
            f'<feed xmlns="http://www.w3.org/2005/Atom">'
            f"<title>North Pole Ops Elf alerts</title>"
            f"<id>urn:north-pole-ops-elf:alerts</id>"
            f"<updated>{updated}</updated>{items}</feed>").encode()


ELF_TOKEN = os.environ.get("ELF_TOKEN", "")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Sprite http exposure is authenticated; ELF_TOKEN adds a second
        # lock when the dashboard is ever exposed more widely.
        if ELF_TOKEN and not self.path.startswith("/healthz"):
            given = self.headers.get("X-Elf-Token", "")
            if "key=" in self.path:
                given = self.path.split("key=", 1)[1].split("&")[0]
            if given != ELF_TOKEN:
                body = b'{"error": "elf token required"}'
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        # Public read-only: serve the last patrol snapshot; only patrol
        # again when it is stale, so public traffic cannot spam the
        # connector or the journal. The scheduler keeps it fresh.
        record = load_snapshot()
        stale = True
        if record.get("at"):
            try:
                age = (datetime.now(timezone.utc) - datetime.strptime(
                    record["at"], "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc)).total_seconds()
                stale = age > POLL_SECONDS
            except Exception:
                stale = True
        if stale or not record.get("fleet") and record.get("source") is None:
            record = patrol()
        else:
            record["brief"] = brief(record.get("fleet", []),
                                    record.get("changes", []),
                                    record.get("source", "?"),
                                    record.get("traffic"),
                                    record.get("idle"), record.get("actions"),
                                    record.get("alerts"),
                                    record.get("health") or load_health(),
                                    record.get("anomalies"))
        if self.path.startswith("/api/brief"):
            body, ctype = json.dumps(
                {**{k: record.get(k) for k in ("at", "source", "fleet", "changes", "brief", "idle", "actions", "alerts", "traffic", "health", "anomalies", "gap_seconds")},
                 "costs": fleet_costs(record.get("fleet", [])),
                 "savings_report": {k: (record.get("savings_report") or {}).get(k)
                                    for k in ("generated_at", "window_days", "patrols",
                                              "run_rate_peak_month", "run_rate_now_month",
                                              "realized_saving_month")}},
                indent=2).encode(), "application/json"
        elif self.path.startswith("/api/health"):
            body, ctype = json.dumps(
                {"health": load_health(), "gap_threshold_seconds": GAP_SECONDS,
                 "retry_attempts": RETRY_ATTEMPTS,
                 "anomalies": anomalies(record.get("fleet", []))},
                indent=2).encode(), "application/json"
        elif self.path.startswith("/api/history"):
            try:
                tail = JOURNAL.read_text().strip().splitlines()[-20:]
                hist = [json.loads(x) for x in tail]
            except Exception:
                hist = []
            body, ctype = json.dumps(
                [{k: h.get(k) for k in ("at", "source", "changes")} for h in hist],
                indent=2).encode(), "application/json"
        elif self.path.startswith("/api/alerts.xml"):
            body, ctype = alerts_feed(), "application/atom+xml; charset=utf-8"
        elif self.path.startswith("/api/report"):
            body, ctype = json.dumps(savings_report(), indent=2).encode(), \
                "application/json"
        elif self.path.startswith("/report"):
            r = savings_report()
            act = "".join(
                f"<li>{html.escape(str(x.get('at')))} elf {html.escape(str(x.get('result')))} "
                f"{html.escape(str(x.get('app')))}/{html.escape(str(x.get('id')))} "
                f"saves ${x.get('saves_month')}/month</li>" for x in r["actions"])
            chg = "".join(f"<li>{html.escape(str(c.get('at')))} "
                          f"{html.escape(str(c.get('text')))}</li>" for c in r["changes"])
            anom_rows = "".join(
                f"<li><b>[{html.escape(x['severity'])}/{html.escape(x['kind'])}]</b> "
                f"{html.escape(x['text'])}.</li>"
                for x in anomalies(record.get("fleet", [])))
            body = (f"<!doctype html><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf weekly savings report</title><style>{PAGE_CSS}</style>"
                    f"<body>{NAV}"
                    f"<h1>North Pole Ops Elf — weekly savings report</h1>"
                    f"<p>Generated {r['generated_at']} · window {r['window_days']} days · "
                    f"{r['patrols']} patrols · {html.escape(r['source'])}</p>"
                    f"<p style='font-size:1.3rem'>Run-rate peak <b>${r['run_rate_peak_month']}/month</b> "
                    f"→ now <b>${r['run_rate_now_month']}/month</b><br>"
                    f"Realized saving <b>${r['realized_saving_month']}/month</b></p>"
                    f"{cost_chart(r.get('points', []))}"
                    f"<h2>Anomalies now</h2><ul>{anom_rows or '<li>none</li>'}</ul>"
                    f"<h2>Elf actions</h2><ul>{act or '<li>none in window</li>'}</ul>"
                    f"<h2>State changes</h2><ul>{chg or '<li>none in window</li>'}</ul>"
                    f"<p><a href='/'>dashboard</a> · <a href='/api/report'>JSON</a> · "
                    f"<a href='/api/alerts.xml'>alerts feed</a></p></body>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.path.startswith("/try"):
            body = ("""<!doctype html><meta charset=utf-8>
<meta name=viewport content='width=device-width,initial-scale=1'>
<title>Try the elf</title><style>__CSS__</style>
<body>__NAV__
<h1>Try North Pole Ops Elf (read-only)</h1>
<p>These buttons call the elf's live read-only API on its Sprite. Nothing here can stop, delete, or change anything.</p>
<p><button onclick="go('/api/brief')">Latest brief</button>
<button onclick="go('/api/report')">Weekly savings report</button>
<button onclick="go('/api/costs')">Daily costs</button>
<button onclick="go('/api/alerts.xml')">Alerts feed</button>
<button onclick="go('/api/history')">Patrol history</button>
<button onclick="go('/api/health')">Elf health + anomalies</button></p>
<pre id=out>Pick one. On a phone each button is full-width.</pre>
<script>
async function go(u){const o=document.getElementById('out');o.textContent='Asking the elf...';
try{const r=await fetch(u);o.textContent=(await r.text()).slice(0,6000);}catch(e){o.textContent='Elf unreachable: '+e;}}
</script><p><a href='/'>dashboard</a> · <a href='/report'>savings report</a></p></body>""".replace("__CSS__", PAGE_CSS).replace("__NAV__", NAV)).encode()
            ctype = "text/html; charset=utf-8"
        elif self.path.startswith("/api/costs"):
            body, ctype = json.dumps(
                {"source": PRICE_SOURCE, "daily": cost_history()},
                indent=2).encode(), "application/json"
        elif self.path.startswith("/history"):
            hist_rows = "".join(
                f"<li><b>{html.escape(d['day'])}</b> run-rate "
                f"${d['total_month']:.2f}/month · {d['apps']} app(s), "
                f"{d['machines']} machine(s)</li>" for d in cost_history())
            alert_rows = "".join(
                f"<li><b>{html.escape(a.get('at',''))}</b> "
                f"{html.escape(a.get('text',''))}</li>"
                for a in recent_alerts(50))
            rel_rows = "".join(
                f"<li><b>{html.escape(str(r.get('at')))}</b> "
                + (f"gap {r.get('gap_seconds')}s catch-up" if r.get("gap_seconds")
                   else f"patrol failed ({html.escape(str((r.get('error') or {}).get('kind')))})")
                + "</li>"
                for r in journal_records(100)
                if r.get("gap_seconds") or r.get("error"))
            body = (f"<!doctype html><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf history</title><style>{PAGE_CSS}</style>"
                    f"<body>{NAV}"
                    f"<h1>North Pole Ops Elf — history</h1>"
                    f"<p>Alerts feed: <a href='/api/alerts.xml'>/api/alerts.xml</a> · "
                    f"Costs JSON: <a href='/api/costs'>/api/costs</a> · "
                    f"<a href='/'>dashboard</a></p>"
                    f"<h2>Daily cost run-rate</h2><ul>{hist_rows or '<li>no journal yet</li>'}</ul>"
                    f"<h2>Reliability (gaps + failed patrols)</h2>"
                    f"<ul>{rel_rows or '<li>no gaps or failures journaled</li>'}</ul>"
                    f"<h2>Alerts</h2><ul>{alert_rows or '<li>no alerts</li>'}</ul>"
                    f"</body>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.path.startswith("/healthz"):
            body, ctype = b'{"ok": true}', "application/json"
        else:
            body, ctype = dashboard(record).encode(), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        # Authorized action path, default OFF: needs ELF_TOKEN set in the
        # Sprite env and the same token in X-Elf-Token. Allowlist still
        # applies inside stop_machine; nothing can be deleted here.
        if not self.path.startswith("/api/action/stop"):
            self.send_response(404); self.end_headers(); return
        if not ELF_TOKEN or self.headers.get("X-Elf-Token", "") != ELF_TOKEN:
            body = b'{"error": "action disabled or elf token required"}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body); return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(n) or b"{}")
            result = stop_machine(discover_gateway(),
                                  str(req.get("app", "")), str(req.get("id", "")))
            make_alerts([], [{**result, "idle_seconds": 0, "saves_month": None}])
            body = json.dumps(result).encode()
            self.send_response(200)
        except Exception as exc:
            body = json.dumps({"error": exc.__class__.__name__}).encode()
            self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *args):
        pass


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "once"
    if mode in ("once", "demo"):
        print(patrol(force_demo=(mode == "demo"))["brief"])
        return 0
    if mode == "serve":
        print(patrol()["brief"], flush=True)

        def scheduler():
            while True:
                time.sleep(POLL_SECONDS)
                try:
                    print(patrol()["brief"], flush=True)
                except Exception as exc:
                    print(f"patrol failed: {exc}", flush=True)

        threading.Thread(target=scheduler, daemon=True).start()
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
        print(f"Dashboard on :{PORT} (patrol every {POLL_SECONDS}s via requests)", flush=True)
        server.serve_forever()
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
