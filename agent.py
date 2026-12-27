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
    stopped = (rootfs_gb * STOPPED_ROOTFS_GB_MONTH) if rootfs_gb else None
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
            } for m in (machines if isinstance(machines, list) else [])],
        })
    return fleet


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


def idle_candidates(fleet: list[dict], now: datetime | None = None) -> list[dict]:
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
            if idle_s >= IDLE_SECONDS:
                c = machine_cost(m)
                save = None
                if c["stopped_month"] is not None:
                    save = round(c["started_month"] - c["stopped_month"], 2)
                out.append({"app": a["name"], "id": m["id"],
                            "idle_seconds": int(idle_s),
                            "started_month": c["started_month"],
                            "stopped_month": c["stopped_month"],
                            "saves_month": save})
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
          idle: list[dict] | None = None,
          actions: list[dict] | None = None,
          alerts: list[dict] | None = None) -> str:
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
    lines.append("Elf suggests: " + "; ".join(recommendations(fleet)))
    for x in idle or []:
        lines.append(
            f"Idle: {x['app']}/{x['id']} started with no state change "
            f"observed for {x['idle_seconds']}s (threshold {IDLE_SECONDS}s); "
            f"stopping saves ${x['saves_month']}/month.")
    for x in actions or []:
        lines.append(f"Action: elf {x['result']} {x['app']}/{x['id']} "
                     f"(mode {ACTION_MODE}, allowlist {sorted(ALLOW_APPS)}).")
    if alerts:
        lines.append("Alert: " + alerts[0]["text"])
    return "\n".join(lines)


def patrol(force_demo: bool = False) -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    gateway = None if force_demo else discover_gateway()
    if gateway:
        fleet, source = fetch_fleet(gateway), "Sprites connector -> Machines API"
    else:
        fleet, source = DEMO_APPS, "DEMO DATA (no connector found)"
    previous = load_snapshot()
    changes = diff_fleet(previous.get("fleet", []), fleet) if previous else \
        ["first patrol: baseline recorded"]
    idle = idle_candidates(fleet) if gateway else []
    actions = []
    for x in idle:
        if ACTION_MODE == "armed":
            actions.append({**x, **stop_machine(gateway, x["app"], x["id"])})
        else:
            actions.append({**x, "result": "would-stop (dry-run)"})
    alerts = make_alerts(changes, actions)
    record = {"at": now_iso(), "source": source, "fleet": fleet,
              "changes": changes, "idle": idle, "actions": actions,
              "alerts": recent_alerts()}
    with JOURNAL.open("a") as fh:
        fh.write(json.dumps(record) + "\n")
    SNAPSHOT.write_text(json.dumps(record, indent=2))
    record["brief"] = brief(fleet, changes, source, idle, actions, recent_alerts())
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
</style></head><body><div class=card>
<h1>{SVG_TREE} North Pole Ops Elf {SVG_SOCK}</h1>
<div class=zig></div>
<p class=src>Personal agent living on a Fly.io Sprite · source: {record['source']} · {record['at']}</p>
<p>{badge}</p>
<pre>{html.escape(record['brief'])}</pre>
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
                                    record.get("idle"), record.get("actions"),
                                    record.get("alerts"))
        if self.path.startswith("/api/brief"):
            body, ctype = json.dumps(
                {**{k: record.get(k) for k in ("at", "source", "fleet", "changes", "brief", "idle", "actions", "alerts")},
                 "costs": fleet_costs(record.get("fleet", []))},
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
