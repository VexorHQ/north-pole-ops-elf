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

DEMO_APPS = [
    {"name": "hackmas", "status": "running", "machines": [
        {"id": "demo-elf-1", "state": "started", "region": "iad",
         "image": "sprites/hackmas", "updated_at": "2026-12-27T01:00:00Z"}]},
    {"name": "old-toy-workshop", "status": "suspended", "machines": [
        {"id": "demo-toy-1", "state": "stopped", "region": "sin",
         "image": "workshop/v2", "updated_at": "2026-12-20T09:30:00Z"}]},
]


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
        fleet.append({
            "name": name,
            "status": app.get("status", "unknown"),
            "machines": [{
                "id": m.get("id", "?"), "state": m.get("state", "unknown"),
                "region": m.get("region", "?"),
                "image": (m.get("config") or {}).get("image", m.get("image", "?")),
                "updated_at": m.get("updated_at", ""),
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


def recommendations(fleet: list[dict]) -> list[str]:
    recs = []
    for a in fleet:
        for m in a["machines"]:
            if m["state"] not in ("started", "stopped"):
                recs.append(f"check {a['name']}/{m['id']}: stuck in '{m['state']}' — "
                            "open the Fly dashboard logs before it pages you at 3am")
            elif m["state"] == "stopped" and a.get("status") == "suspended":
                recs.append(f"{a['name']}/{m['id']} is stopped in a suspended app — "
                            "if you forgot it, destroying it stops the volume bill; "
                            "if not, wake it deliberately")
    started = [f"{a['name']}/{m['id']}" for a in fleet for m in a["machines"]
               if m["state"] == "started"]
    if len(started) > 3:
        recs.append(f"{len(started)} machines started — confirm each still earns "
                    "its keep; idle machines are the quietest line on the bill")
    return recs or ["nothing to fix. Let the elf patrol again later."]


def brief(fleet: list[dict], changes: list[str], source: str) -> str:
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
    lines.append("Elf suggests: " + "; ".join(recommendations(fleet)))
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
    record = {"at": now_iso(), "source": source, "fleet": fleet, "changes": changes}
    with JOURNAL.open("a") as fh:
        fh.write(json.dumps(record) + "\n")
    SNAPSHOT.write_text(json.dumps(record, indent=2))
    record["brief"] = brief(fleet, changes, source)
    return record


def dashboard(record: dict) -> str:
    rows = "".join(
        f"<tr><td>{html.escape(str(a['name']))}</td><td>{html.escape(str(m['id']))}</td><td>{html.escape(str(m['state']))}</td>"
        f"<td>{html.escape(str(m['region']))}</td><td>{html.escape(str(m['image']))}</td></tr>"
        for a in record["fleet"] for m in a["machines"]) or \
        "<tr><td colspan=5>No machines yet.</td></tr>"
    changes = "".join(f"<li>{html.escape(c)}</li>" for c in record["changes"]) or "<li>No changes.</li>"
    return f"""<!doctype html><html><head><meta charset=utf-8>
<title>North Pole Ops Elf</title><style>
body{{font-family:Georgia,serif;background:#7a1020;color:#fff8e7;margin:0;padding:2rem;
background-image:repeating-linear-gradient(45deg,#7a1020 0 28px,#14532d 28px 56px,#7a1020 56px 84px)}}
.card{{background:#fff8e7;color:#33241a;border:6px dashed #14532d;border-radius:18px;
padding:1.5rem;max-width:860px;margin:auto;box-shadow:0 12px 40px #0008}}
h1{{margin:.2rem 0}} .src{{font-style:italic}} table{{width:100%;border-collapse:collapse}}
td,th{{border-bottom:2px dotted #b91c1c;padding:.45rem;text-align:left}}
pre{{white-space:pre-wrap;background:#14532d;color:#fff8e7;padding:1rem;border-radius:10px}}
</style></head><body><div class=card>
<h1>🎄 North Pole Ops Elf 🧦</h1>
<p class=src>Personal agent living on a Fly.io Sprite · source: {record['source']} · {record['at']}</p>
<pre>{html.escape(record['brief'])}</pre>
<h2>Fleet</h2><table><tr><th>App</th><th>Machine</th><th>State</th><th>Region</th><th>Image</th></tr>{rows}</table>
<h2>Since last patrol</h2><ul>{changes}</ul>
<p>Token stays in the Sprites connector. This elf never sees it.</p>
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
            record.setdefault("brief", brief(record.get("fleet", []),
                                             record.get("changes", []),
                                             record.get("source", "?")))
        if self.path.startswith("/api/brief"):
            body, ctype = json.dumps(
                {k: record[k] for k in ("at", "source", "fleet", "changes", "brief")},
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
