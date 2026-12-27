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

import calendar
import csv
import gzip
import hashlib
import hmac
import io
import html
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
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
# Round 7 (forecast + policy + judge docs): a read-only savings policy
# file the elf and the outside operator both obey, and an end-of-month
# cost forecast with honest assumptions from the real journal.
POLICY_FILE = Path(os.environ.get(
    "ELF_POLICY_FILE", Path(__file__).parent / "policy.json"))
POLICY_HISTORY = STATE_DIR / "policy-history.jsonl"
# Round 9 (budget guard + judge timeline + resilience): a monthly budget
# in the policy with 50/80/100% staged warnings, one chronological
# timeline of journal/alerts/actions/costs, and rate limits + a patrol
# lock so public traffic cannot spam the connector or the journal.
BUDGET_STATE = STATE_DIR / "budget-state.json"
RATE_LIMIT_PER_MIN = int(os.environ.get("ELF_RATE_LIMIT_PER_MIN", "60"))
# Round 10 (submit readiness + latency + accessibility): public GET
# responses are cached in memory for a few seconds, gzipped, and carry
# ETag/Cache-Control so repeat judge visits are cheap. The cache TTL is
# far below the patrol interval and every response carries Age +
# X-Elf-Cache, so cached data can never masquerade as a fresh patrol;
# /healthz is never cached.
RESPONSE_CACHE_SECONDS = int(os.environ.get("ELF_RESPONSE_CACHE_SECONDS", "30"))
# Round 13 (skill v2: API docs + journal retention + measured coverage):
# the journal grows one line per patrol forever on the Sprite disk, so
# old lines compact into an aggregate archive (counts/span/peak kept,
# raw lines beyond the cap dropped, labelled). Default cap is far
# above today's journal, so nothing real is compacted yet.
JOURNAL_MAX_LINES = int(os.environ.get("ELF_JOURNAL_MAX_LINES", "5000"))
ARCHIVE = STATE_DIR / "archive.json"
_RESPONSE_CACHE = {}
_RESPONSE_CACHE_LOCK = threading.Lock()


def etag_for(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:16] + '"'


def cache_get(path: str):
    with _RESPONSE_CACHE_LOCK:
        hit = _RESPONSE_CACHE.get(path)
    if not hit:
        return None
    stored_at, body, ctype = hit
    age = time.time() - stored_at
    if age > RESPONSE_CACHE_SECONDS:
        return None
    return body, ctype, age


def cache_put(path: str, body: bytes, ctype: str) -> None:
    with _RESPONSE_CACHE_LOCK:
        if len(_RESPONSE_CACHE) > 64:
            _RESPONSE_CACHE.clear()
        _RESPONSE_CACHE[path] = (time.time(), body, ctype)

PATROL_LOCK = threading.Lock()
_RATE_LOCK = threading.Lock()
_RATE_HITS: dict[str, list[float]] = {}
_RATE_REJECTED = {"count": 0}
_RESPONSE_CACHE: dict[str, tuple[float, bytes, str]] = {}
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


def compact_journal(max_lines: int | None = None) -> dict | None:
    """Round 13 retention: when the journal exceeds the cap, fold the
    oldest lines into state/archive.json aggregates (patrol count, time
    span, peak run-rate, change/alert counts) and keep the newest
    max_lines raw. Aggregates accumulate across compactions, so totals
    stay honest; raw detail beyond the cap is gone and the archive
    says so. Returns the archive summary when it compacted, else None."""
    cap = JOURNAL_MAX_LINES if max_lines is None else max_lines
    if cap < 10:
        return None
    try:
        lines = JOURNAL.read_text().strip().splitlines()
    except Exception:
        return None
    if len(lines) <= cap:
        return None
    old, keep = lines[:-cap], lines[-cap:]
    archive = {}
    try:
        archive = json.loads(ARCHIVE.read_text())
    except Exception:
        pass
    peak = archive.get("peak_run_rate_month") or 0
    changes = archive.get("changes") or 0
    errors = archive.get("failed_patrols") or 0
    first_at = archive.get("first_at")
    last_at = archive.get("last_at")
    for line in old:
        try:
            r = json.loads(line)
        except Exception:
            continue
        first_at = first_at or r.get("at")
        last_at = r.get("at") or last_at
        changes += len(r.get("changes") or [])
        errors += 1 if r.get("error") else 0
        if r.get("fleet"):
            peak = max(peak, fleet_costs(r["fleet"])["total_month"])
    archive = {
        "compacted_patrols": (archive.get("compacted_patrols") or 0) + len(old),
        "first_at": first_at, "last_at": last_at,
        "peak_run_rate_month": round(peak, 2), "changes": changes,
        "failed_patrols": errors, "cap_lines": cap,
        "note": "raw journal lines beyond the cap were compacted into "
                "these aggregates; newest lines stay raw",
        "updated_at": now_iso(),
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _tmp = ARCHIVE.with_suffix(".tmp")
    _tmp.write_text(json.dumps(archive, indent=2))
    _tmp.replace(ARCHIVE)
    _jtmp = JOURNAL.with_suffix(".tmp")
    _jtmp.write_text("\n".join(keep) + "\n")
    _jtmp.replace(JOURNAL)
    return archive


def patrol_coverage(records: list[dict] | None = None) -> dict:
    """Round 13 measured coverage: of the observed journal window, how
    much time sits between patrols at the expected interval vs in
    gaps (Sprite asleep). Honest labels: this measures journal
    coverage, not uptime of anything else."""
    records = records if records is not None else journal_records(5000)
    times = [t for t in (parse_iso(r.get("at", "")) for r in records) if t]
    if len(times) < 2:
        return {"patrols": len(times), "window_seconds": 0,
                "gap_seconds_total": 0, "gaps": 0,
                "coverage_pct": None,
                "note": "need at least 2 patrols to measure coverage"}
    window = (times[-1] - times[0]).total_seconds()
    gap_total, gaps = 0.0, 0
    for a, b in zip(times, times[1:]):
        delta = (b - a).total_seconds()
        if delta > GAP_SECONDS:
            gaps += 1
            gap_total += delta - POLL_SECONDS
    coverage = round(100 * max(0.0, window - gap_total) / window, 1) \
        if window else None
    return {"patrols": len(times), "window_seconds": int(window),
            "gap_seconds_total": int(gap_total), "gaps": gaps,
            "coverage_pct": coverage,
            "expected_interval_seconds": POLL_SECONDS,
            "note": "journal coverage of the observed window; gap time "
                    "beyond one expected interval counts as uncovered"}


GENESIS_HASH = "0" * 64


def _record_hash(record: dict) -> str:
    payload = {k: v for k, v in record.items() if k != "hash"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False)
    return hashlib.sha256(
        (str(record.get("prev_hash") or GENESIS_HASH) + canonical)
        .encode()).hexdigest()


def append_journal(record: dict) -> dict:
    """Round 14 tamper-evident journal: every new patrol record carries
    a sequence number and a SHA-256 hash chained to the previous
    record, so editing or deleting a journaled patrol after the fact
    breaks verification. Records written before round 14 have no hash
    and are reported as legacy, never silently trusted."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    prev_hash, seq = GENESIS_HASH, 1
    try:
        lines = JOURNAL.read_text().strip().splitlines()
    except Exception:
        lines = []
    if lines:
        try:
            last = json.loads(lines[-1])
            prev_hash = last.get("hash") or _record_hash(
                {**last, "prev_hash": GENESIS_HASH})
            seq = int(last.get("seq") or len(lines)) + 1
        except Exception:
            seq = len(lines) + 1
    record["seq"] = seq
    record["prev_hash"] = prev_hash
    record["hash"] = _record_hash(record)
    with JOURNAL.open("a") as fh:
        fh.write(json.dumps(record) + "\n")
    compact_journal()
    return record


def verify_journal() -> dict:
    """Recompute the hash chain over the raw journal file. Legacy
    (pre-round-14) lines are counted separately; the first hashed
    record's prev_hash is the anchor (it may point at a compacted or
    legacy predecessor). Any edited hashed record fails."""
    try:
        lines = [x for x in JOURNAL.read_text().strip().splitlines() if x]
    except Exception:
        lines = []
    legacy = hashed = 0
    failures, prev_hash, anchor = [], None, None
    last_seq = None
    for i, line in enumerate(lines, 1):
        try:
            r = json.loads(line)
        except Exception:
            failures.append({"line": i, "problem": "not valid JSON"})
            continue
        if not r.get("hash"):
            legacy += 1
            continue
        hashed += 1
        if anchor is None:
            anchor = r.get("prev_hash")
        elif prev_hash is not None and r.get("prev_hash") != prev_hash:
            failures.append({"line": i, "seq": r.get("seq"),
                             "problem": "prev_hash does not match the "
                                        "previous hashed record"})
        if _record_hash(r) != r.get("hash"):
            failures.append({"line": i, "seq": r.get("seq"),
                             "problem": "hash mismatch: record was "
                                        "edited after journaling"})
        if last_seq is not None and isinstance(r.get("seq"), int) \
                and r["seq"] != last_seq + 1:
            failures.append({"line": i, "seq": r.get("seq"),
                             "problem": f"sequence gap after {last_seq}"})
        prev_hash = r.get("hash")
        last_seq = r.get("seq") if isinstance(r.get("seq"), int) else last_seq
    return {"ok": not failures, "lines": len(lines), "hashed": hashed,
            "legacy_unhashed": legacy, "anchor_prev_hash": anchor,
            "head_hash": prev_hash, "last_seq": last_seq,
            "failures": failures,
            "note": "SHA-256 chain over patrol records; legacy lines "
                    "pre-date round 14 and are counted, not trusted"}


def doctor_checks(record: dict) -> dict:
    """Round 14 self-diagnosis: the elf checks its own wiring and
    reports pass/warn/fail per check with the measured value, so a
    judge (or the owner at 3am) sees what is actually wrong instead
    of a green badge. Read-only; checks never change anything."""
    checks = []

    def add(name, status, detail):
        checks.append({"check": name, "status": status, "detail": detail})

    source = str(record.get("source") or "")
    if "Sprites connector" in source:
        add("connector", "pass", f"source: {source}")
    elif "STALE" in source:
        add("connector", "warn", f"source: {source}")
    else:
        add("connector", "warn", f"source: {source or 'unknown'} "
                                 "(demo data, no connector)")
    st = status_summary(record)
    age = st["last_patrol_age_seconds"]
    if age is None:
        add("patrol freshness", "fail", "no patrol timestamp recorded")
    elif age <= POLL_SECONDS * 1.5:
        add("patrol freshness", "pass",
            f"last patrol {age}s ago (interval {POLL_SECONDS}s)")
    else:
        add("patrol freshness", "warn",
            f"last patrol {age}s ago; Sprite may be asleep")
    health = load_health()
    fails = health.get("consecutive_failures", 0)
    add("patrol failures", "pass" if not fails else "warn",
        f"{fails} consecutive failure(s)"
        + (f", last error {(health.get('last_error') or {}).get('kind')}"
           if fails else ""))
    cov = st["coverage"]
    pct = cov.get("coverage_pct")
    add("journal coverage",
        "pass" if pct is not None and pct >= 80 else "warn",
        f"{pct}% over {cov['patrols']} patrols, {cov['gaps']} gap(s)"
        if pct is not None else "not enough patrols to measure")
    ver = verify_journal()
    add("journal integrity", "pass" if ver["ok"] and ver["hashed"] else
        ("fail" if not ver["ok"] else "warn"),
        f"{ver['hashed']} hashed, {ver['legacy_unhashed']} legacy, "
        f"{len(ver['failures'])} failure(s)")
    pol = load_policy()
    narrow = set(pol.get("allow_apps") or []) <= ALLOW_APPS
    add("policy allowlist", "pass" if narrow else "fail",
        f"policy {sorted(pol.get('allow_apps') or [])} within env "
        f"allowlist {sorted(ALLOW_APPS)}; mode {pol.get('action_mode')}")
    budget = record.get("budget") or {}
    level = budget.get("level")
    add("budget", "pass" if level in (None, "ok", "notice") else "warn",
        f"level {level}, run-rate ${st['run_rate_month']}/month")
    try:
        state_bytes = sum(p.stat().st_size for p in STATE_DIR.glob("*")
                          if p.is_file())
        writable = os.access(STATE_DIR, os.W_OK)
    except Exception:
        state_bytes, writable = 0, False
    add("state disk", "pass" if writable else "fail",
        f"{state_bytes} bytes in state/, writable={writable}, "
        f"journal cap {JOURNAL_MAX_LINES} lines")
    add("routes", "pass", f"{len(GET_ROUTES)} exact GET routes, "
                          "OpenAPI generated from the same table")
    add("anomalies", "pass" if not st["anomalies"] else "warn",
        f"{st['anomalies']} anomaly(ies) flagged with dollar figures")
    overall = ("fail" if any(c["status"] == "fail" for c in checks)
               else "warn" if any(c["status"] == "warn" for c in checks)
               else "pass")
    return {"overall": overall, "round": 14, "checked_at": now_iso(),
            "checks": checks,
            "note": "read-only self-diagnosis; warn is honest, not broken"}


def share_card_svg(record: dict) -> bytes:
    """Round 14 dynamic share card: a 1200x630 sweater SVG generated
    from the live patrol numbers, for the X post / judge link preview.
    Numbers come from the same record as the dashboard; nothing is
    baked in."""
    st = status_summary(record)
    rep = record.get("savings_report") or {}
    peak = rep.get("run_rate_peak_month")
    now_rate = st["run_rate_month"]
    saving = rep.get("realized_saving_month")
    cov = st["coverage"].get("coverage_pct")
    esc = html.escape
    lines = [
        ("North Pole Ops Elf", 92, "#7a1020", "bold"),
        ("patrols my Fly.io fleet from a Sprite", 44, "#33241a", "normal"),
        (f"${peak}/month peak -> ${now_rate}/month now"
         if peak is not None else f"${now_rate}/month run-rate",
         58, "#14532d", "bold"),
        (f"realized saving ${saving}/month · coverage {cov}% · "
         f"{st['apps']} apps / {st['machines']} machines"
         if saving is not None else
         f"{st['apps']} apps / {st['machines']} machines",
         40, "#33241a", "normal"),
        ("token never enters the Sprite · #Hackmas", 38, "#7a1020",
         "normal"),
    ]
    text = "".join(
        f'<text x="600" y="{150 + i * 95}" text-anchor="middle" '
        f'font-family="Georgia,serif" font-size="{size}" '
        f'font-weight="{weight}" fill="{color}">{esc(t)}</text>'
        for i, (t, size, color, weight) in enumerate(lines))
    stripes = "".join(
        f'<rect y="{i * 70}" width="1200" height="34" fill="{c}"/>'
        for i, c in enumerate(
            ["#7a1020", "#facc15", "#14532d", "#38bdf8", "#b91c1c",
             "#fff8e7", "#7a1020", "#facc15", "#14532d"]))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="1200" '
            f'height="630" viewBox="0 0 1200 630" role="img" '
            f'aria-label="North Pole Ops Elf share card">'
            f'<rect width="1200" height="630" fill="#fff8e7"/>'
            f'{stripes}<rect x="70" y="60" width="1060" height="510" '
            f'rx="36" fill="#fff8e7" stroke="#14532d" stroke-width="10"/>'
            f'{text}</svg>').encode()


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


def default_policy() -> dict:
    return {"version": 1, "idle_seconds": IDLE_SECONDS,
            "allow_apps": sorted(ALLOW_APPS),
            "min_saving_month": 0.10, "quiet_hours_utc": None,
            "budget_month": 0.50,
            "action_mode": ACTION_MODE}


def load_policy() -> dict:
    """Savings policy from policy.json, validated and clamped.

    Safety invariants no policy file can break: the effective allowlist
    is the INTERSECTION of the policy list and the owner's env allowlist
    (a policy can only narrow who may be stopped, never widen it), idle
    threshold is clamped to [60s, 24h], and the public endpoint is
    read-only. A broken/absent file falls back to safe defaults and
    says so in "source".
    """
    pol = default_policy()
    source = "defaults (no policy file)"
    try:
        raw = json.loads(POLICY_FILE.read_text())
        if isinstance(raw, dict):
            source = f"policy file {POLICY_FILE.name}"
            pol["idle_seconds"] = min(86400, max(60, int(
                raw.get("idle_seconds", pol["idle_seconds"]))))
            pol["min_saving_month"] = max(0.0, float(
                raw.get("min_saving_month", pol["min_saving_month"])))
            # Budget guard (round 9): monthly $ budget, clamped sane.
            # 0 disables the guard; it never widens any allowlist.
            pol["budget_month"] = min(100000.0, max(0.0, float(
                raw.get("budget_month", pol["budget_month"]))))
            if isinstance(raw.get("allow_apps"), list):
                pol["allow_apps"] = sorted(
                    {str(a) for a in raw["allow_apps"]} & ALLOW_APPS)
            q = raw.get("quiet_hours_utc")
            if isinstance(q, dict) and q.get("start") is not None \
                    and q.get("end") is not None:
                # Round 8: "HH:MM" minute precision (or legacy int hour).
                def _q(v):
                    s = str(v)
                    if ":" in s:
                        h, m = s.split(":", 1)
                        return f"{int(h) % 24:02d}:{int(m) % 60:02d}"
                    return int(v) % 24
                pol["quiet_hours_utc"] = {"start": _q(q["start"]),
                                          "end": _q(q["end"])}
            if raw.get("action_mode") in ("dry-run", "armed"):
                # Policy may only de-escalate: armed requires env armed too.
                pol["action_mode"] = ("armed" if raw["action_mode"] == "armed"
                                      and ACTION_MODE == "armed" else "dry-run")
            pol["version"] = raw.get("version", 1)
    except FileNotFoundError:
        pass
    except Exception as exc:
        source = f"defaults (policy file unreadable: {exc.__class__.__name__})"
    pol["source"] = source
    pol["env_allow_apps"] = sorted(ALLOW_APPS)
    pol["fingerprint"] = hashlib.sha256(json.dumps(
        {k: pol[k] for k in ("version", "idle_seconds", "allow_apps",
                             "min_saving_month", "quiet_hours_utc",
                             "budget_month",
                             "action_mode")}, sort_keys=True).encode()).hexdigest()[:12]
    return pol


def _quiet_minutes(v) -> int:
    s = str(v)
    if ":" in s:
        h, m = s.split(":", 1)
        return (int(h) % 24) * 60 + int(m) % 60
    return (int(v) % 24) * 60


def in_quiet_hours(policy: dict, now: datetime | None = None) -> bool:
    q = (policy or {}).get("quiet_hours_utc")
    if not q:
        return False
    now = now or datetime.now(timezone.utc)
    cur = now.hour * 60 + now.minute
    start, end = _quiet_minutes(q["start"]), _quiet_minutes(q["end"])
    if start == end:
        return False
    return start <= cur < end if start < end else cur >= start or cur < end


def journal_policy_change(policy: dict) -> str | None:
    """Append to policy-history when the fingerprint changes; return a
    journal change line so the patrol record + alert show it."""
    last = None
    try:
        last = json.loads(POLICY_HISTORY.read_text().strip().splitlines()[-1])
    except Exception:
        pass
    if last and last.get("fingerprint") == policy["fingerprint"]:
        return None
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {"at": now_iso(), **{k: policy[k] for k in (
        "fingerprint", "version", "idle_seconds", "allow_apps",
        "min_saving_month", "quiet_hours_utc", "budget_month",
        "action_mode", "source")}}
    with POLICY_HISTORY.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")
    if last is None:
        return (f"policy loaded ({policy['source']}): idle>={policy['idle_seconds']}s, "
                f"allowlist {policy['allow_apps']}, min saving "
                f"${policy['min_saving_month']:.2f}/month, quiet hours "
                f"{policy['quiet_hours_utc']}, budget "
                f"${policy.get('budget_month', 0):.2f}/month, mode "
                f"{policy['action_mode']}")
    return (f"policy changed {last.get('fingerprint')} -> {policy['fingerprint']}: "
            f"idle>={policy['idle_seconds']}s, allowlist {policy['allow_apps']}, "
            f"min saving ${policy['min_saving_month']:.2f}/month, quiet hours "
            f"{policy['quiet_hours_utc']}, budget "
            f"${policy.get('budget_month', 0):.2f}/month, mode "
            f"{policy['action_mode']}")


def cost_forecast(fleet: list[dict], records: list[dict] | None = None,
                  now: datetime | None = None,
                  idle: list[dict] | None = None) -> dict:
    """End-of-month cost forecast from the real journal, assumptions out loud.

    Accrued = step-integration of observed run-rates over the journal
    window only (the part of the month before the first patrol is
    unknown and excluded, never invented). Remaining days are priced at
    each scenario's run-rate over Fly's 30-day month. Scenarios: stay
    (current rate), idle-stop (allowlisted idle machines stopped),
    rightsize (started machines over 256MB shrunk to 256MB), and trend
    (least-squares slope of journal run-rates, end rate clamped >= 0).
    """
    now = now or datetime.now(timezone.utc)
    records = records if records is not None else journal_records(500)
    points = []
    for r in records:
        t = parse_iso(r.get("at", ""))
        if t and r.get("fleet") is not None:
            points.append((t, fleet_costs(r["fleet"])["total_month"]))
    current = fleet_costs(fleet)["total_month"]
    if not points or points[-1][1] != current:
        points.append((now, current))
    points.sort()
    accrued = 0.0
    for (t0, rate), (t1, _) in zip(points, points[1:]):
        accrued += rate * max(0.0, (t1 - t0).total_seconds()) / 86400 / 30
    span_hours = (points[-1][0] - points[0][0]).total_seconds() / 3600
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    remaining_days = max(0.0, days_in_month - now.day
                         + (24 - now.hour) / 24)
    idle_save = round(sum(x.get("saves_month") or 0 for x in (idle or [])), 2)
    if idle is None:  # potential: every started allowlisted machine
        idle_save = round(sum(
            max(0.0, machine_cost(m)["started_month"]
                - (machine_cost(m)["stopped_month"] or 0))
            for a in fleet if a["name"] in load_policy()["allow_apps"]
            for m in a["machines"] if m["state"] == "started"), 2)
    rightsize_save = 0.0
    for a in fleet:
        for m in a["machines"]:
            mem = int((m.get("guest") or {}).get("memory_mb", 256))
            if m["state"] == "started" and mem > 256:
                smaller = dict(m, guest={**(m.get("guest") or {}),
                                         "memory_mb": 256})
                rightsize_save += max(0.0, machine_cost(m)["started_month"]
                                      - machine_cost(smaller)["started_month"])
    rightsize_save = round(rightsize_save, 2)
    slope = 0.0
    if len(points) >= 2 and span_hours > 0:
        xs = [(t - points[0][0]).total_seconds() / 86400 for t, _ in points]
        ys = [r for _, r in points]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        denom = sum((x - mx) ** 2 for x in xs)
        slope = (sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
                 if denom else 0.0)
    peak_rate = max((r for _, r in points), default=current)
    trend_end_rate = min(peak_rate, max(0.0, current + slope * remaining_days))
    trend_rate = (current + trend_end_rate) / 2 if span_hours >= 24 else current

    def scenario(rate):
        return {"run_rate_month": round(rate, 2),
                "projected_month_total": round(
                    accrued + rate * remaining_days / 30, 2)}
    confidence = ("medium" if len(points) >= 10 and span_hours >= 24 else
                  "low (journal window under a day)" if span_hours < 24
                  else "low")
    return {
        "generated_at": now_iso(), "month": now.strftime("%Y-%m"),
        "days_in_month": days_in_month,
        "remaining_days": round(remaining_days, 2),
        "journal_patrols": len(points),
        "journal_span_hours": round(span_hours, 2),
        "accrued_observed_month": round(accrued, 4),
        "current_run_rate_month": current,
        "trend_slope_month_per_day": round(slope, 4),
        "trend_end_run_rate_month": round(trend_end_rate, 2),
        "confidence": confidence,
        "scenarios": {
            "stay": scenario(current),
            "idle_stop": {**scenario(max(0.0, current - idle_save)),
                          "saves_month": idle_save},
            "rightsize": {**scenario(max(0.0, current - rightsize_save)),
                          "saves_month": rightsize_save},
            "trend": {**scenario(trend_rate),
                      "note": ("least-squares slope, end rate clamped to "
                               "observed peak" if span_hours >= 24 else
                               "journal under a day: trend held at current "
                               "rate instead of extrapolating start/stop "
                               "examples")},
        },
        "assumptions": [
            "accrued covers only the observed journal window; cost before "
            "the first patrol this month is unknown and excluded",
            "remaining days priced at each scenario run-rate over a "
            "30-day month (Fly list prices, excludes egress/snapshots)",
            "idle-stop saves only allowlisted idle machines; rightsize "
            "shrinks started machines over 256MB to 256MB",
            "trend is a least-squares slope of journal run-rates; with a "
            "short journal it mostly reflects start/stop examples",
        ],
        "source": PRICE_SOURCE + "; journal on Sprite disk",
    }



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
                    traffic: dict | None = None,
                    policy: dict | None = None,
                    ignore_quiet: bool = False) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    policy = policy or load_policy()
    if in_quiet_hours(policy, now) and not ignore_quiet:
        return []  # quiet hours: elf watches, never requests a stop
    out = []
    for a in fleet:
        if a["name"] not in policy["allow_apps"]:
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
            if idle_s >= policy["idle_seconds"]:
                c = machine_cost(m)
                save = None
                if c["stopped_month"] is not None:
                    save = round(c["started_month"] - c["stopped_month"], 2)
                if save is not None and save < policy["min_saving_month"]:
                    continue  # below the policy's minimum worthwhile saving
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
    if app not in load_policy()["allow_apps"]:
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


def whatif(fleet: list[dict], app: str | None = None,
           machine_id: str | None = None,
           action: str | None = None) -> dict:
    """Round 8: read-only what-if simulator over the REAL fleet.

    Pure arithmetic on the last patrol snapshot: stopping a machine,
    moving it to a cheaper known region, rightsizing memory to 256MB,
    or deleting an orphan volume are priced in $/month with assumptions
    printed. Nothing here calls the connector or changes anything; the
    elf still cannot delete, and volume deletion is simulation only.
    """
    current_total = fleet_costs(fleet)["total_month"]
    scenarios = []

    def add(kind, app_name, target, new_total, note):
        scenarios.append({
            "action": kind, "app": app_name, "target": target,
            "current_run_rate_month": current_total,
            "simulated_run_rate_month": round(new_total, 2),
            "delta_month": round(new_total - current_total, 2),
            "saves_month": round(current_total - new_total, 2),
            "note": note})

    for a in fleet:
        if app and a["name"] != app:
            continue
        attached = {m["id"] for m in a["machines"]}
        for m in a["machines"]:
            if machine_id and m["id"] != machine_id:
                continue
            c = machine_cost(m)
            if not action or action == "stop":
                if m["state"] == "started":
                    add("stop", a["name"], m["id"],
                        current_total - c["current_month"]
                        + (c["stopped_month"] or 0),
                        f"started ${c['started_month']}/month -> stopped "
                        f"rootfs rent ${c['stopped_month']}/month; restart "
                        "later costs the started rate again")
                else:
                    add("stop", a["name"], m["id"], current_total,
                        f"already {m['state']}: stopping saves $0 now; "
                        f"starting it would cost ${c['started_month']}/month")
            if not action or action == "region":
                for region in ("iad",):
                    if m.get("region") == region:
                        continue
                    moved = machine_cost({**m, "region": region})
                    cur = (moved["started_month"] if m["state"] == "started"
                           else c["current_month"])
                    add(f"move-region-{region}", a["name"], m["id"],
                        current_total - c["current_month"] + cur,
                        f"{m.get('region')} -> {region}: started rate "
                        f"${c['started_month']} -> ${moved['started_month']}"
                        "/month (region factor from pricing docs example; "
                        "latency/data-residency not priced)")
            if not action or action == "rightsize":
                mem = int((m.get("guest") or {}).get("memory_mb", 256))
                if mem > 256:
                    smaller = machine_cost({**m, "guest": {
                        **(m.get("guest") or {}), "memory_mb": 256}})
                    cur = (smaller["started_month"]
                           if m["state"] == "started" else c["current_month"])
                    add("rightsize-256mb", a["name"], m["id"],
                        current_total - c["current_month"] + cur,
                        f"{mem}MB -> 256MB: started rate "
                        f"${c['started_month']} -> "
                        f"${smaller['started_month']}/month; only safe if "
                        "the app fits in 256MB (elf cannot know)")
        if not machine_id and (not action or action == "volume"):
            for v in a.get("volumes", []):
                rent = round(v.get("size_gb", 0) * VOLUME_GB_MONTH, 2)
                orphan = v.get("attached_machine_id") not in attached
                add("delete-volume-simulation", a["name"],
                    v.get("name") or v.get("id"),
                    current_total - rent,
                    f"{v.get('size_gb')}GB volume rent ${rent}/month; "
                    + ("attached to no machine (orphan)" if orphan else
                       f"attached to {v.get('attached_machine_id')}")
                    + "; SIMULATION ONLY — the elf never deletes, and "
                      "deleting a volume destroys its data")
    scenarios.sort(key=lambda s: -s["saves_month"])
    return {"generated_at": now_iso(), "read_only": True,
            "current_run_rate_month": current_total,
            "scenarios": scenarios,
            "assumptions": [
                "priced from the last patrol snapshot of the real fleet; "
                "no connector call, nothing is changed",
                PRICE_SOURCE + "; 30-day month; excludes egress/snapshots",
                "stop keeps rootfs rent; region move uses docs region "
                "factors (unknown regions are floor estimates)",
                "volume deletion is simulated only and would destroy data; "
                "the elf has no delete verb anywhere"],
            "source": PRICE_SOURCE}


def budget_guard(fleet: list[dict], forecast: dict | None = None,
                 policy: dict | None = None,
                 idle: list[dict] | None = None) -> dict:
    """Round 9: monthly budget guard with staged 50/80/100% warnings.

    The guard compares BOTH the current run-rate ($/month if nothing
    changes) and the forecast stay month-total against the policy
    budget; the level is driven by whichever ratio is higher, and both
    ratios are printed so nobody has to guess. It only warns and
    recommends with dollars — stopping stays allowlist-only through the
    existing idle path, and budget pressure never widens it.
    """
    policy = policy or load_policy()
    budget = float(policy.get("budget_month") or 0)
    run_rate = fleet_costs(fleet)["total_month"]
    stay_total = None
    if forecast:
        stay_total = forecast["scenarios"]["stay"]["projected_month_total"]
    if budget <= 0:
        return {"enabled": False, "budget_month": budget,
                "run_rate_month": run_rate, "level": "disabled",
                "note": "budget_month is 0 in policy: guard disabled"}
    run_pct = run_rate / budget * 100
    fc_pct = (stay_total / budget * 100) if stay_total is not None else None
    pct = max(run_pct, fc_pct or 0)
    level = ("exceeded" if pct >= 100 else "warning" if pct >= 80 else
             "notice" if pct >= 50 else "ok")
    crossed = [t for t in (50, 80, 100) if pct >= t]
    next_t = next((t for t in (50, 80, 100) if pct < t), None)
    recs = []
    idle_save = round(sum(x.get("saves_month") or 0 for x in (idle or [])), 2)
    if idle_save > 0:
        recs.append({"action": "stop idle allowlisted machines",
                     "saves_month": idle_save,
                     "note": "through the existing allowlist idle path only"})
    for s in whatif(fleet)["scenarios"]:
        if s["saves_month"] > 0 and len(recs) < 5:
            recs.append({"action": f"{s['action']} {s['app']}/{s['target']}",
                         "saves_month": s["saves_month"],
                         "note": s["note"]})
    if not recs:
        recs.append({"action": "no saving scenario above $0 right now",
                     "saves_month": 0.0,
                     "note": "fleet is already stopped/asleep; starting a "
                             "machine is what would spend the budget"})
    return {
        "enabled": True, "budget_month": round(budget, 2),
        "run_rate_month": run_rate, "run_rate_pct_of_budget": round(run_pct, 1),
        "forecast_stay_month_total": stay_total,
        "forecast_pct_of_budget": round(fc_pct, 1) if fc_pct is not None else None,
        "pct_of_budget": round(pct, 1), "level": level,
        "thresholds_crossed_pct": crossed,
        "next_threshold_pct": next_t,
        "next_threshold_at_month": (round(budget * next_t / 100, 2)
                                    if next_t else None),
        "headroom_month": round(budget - run_rate, 2),
        "recommendations": recs,
        "assumptions": [
            "level uses the higher of run-rate/budget and forecast "
            "stay-total/budget; both ratios are shown",
            "run-rate is $/month if the fleet stays exactly as-is "
            f"({PRICE_SOURCE}; excludes egress/snapshots)",
            "budget pressure never widens the stop allowlist and never "
            "deletes anything; recommendations are priced what-ifs"],
        "source": PRICE_SOURCE + "; policy budget_month",
    }


def journal_budget_change(guard: dict) -> str | None:
    """Journal + alert only when the budget level (or budget itself)
    changes, so a steady notice does not flood the journal/alerts."""
    if not guard.get("enabled"):
        return None
    key = f"{guard['level']}|{guard['budget_month']}"
    last = {}
    try:
        last = json.loads(BUDGET_STATE.read_text())
    except Exception:
        pass
    if last.get("key") == key:
        return None
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BUDGET_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"key": key, "level": guard["level"],
                               "budget_month": guard["budget_month"],
                               "at": now_iso()}))
    tmp.replace(BUDGET_STATE)
    top = guard["recommendations"][0] if guard["recommendations"] else {}
    return (f"budget guard [{guard['level']}]: run-rate "
            f"${guard['run_rate_month']:.2f}/month is "
            f"{guard['pct_of_budget']:.0f}% of the "
            f"${guard['budget_month']:.2f}/month budget "
            f"(thresholds crossed {guard['thresholds_crossed_pct'] or 'none'}); "
            f"headroom ${guard['headroom_month']:.2f}/month; top "
            f"recommendation: {top.get('action')} saves "
            f"${top.get('saves_month', 0):.2f}/month")


def timeline(app: str | None = None, kind: str | None = None,
             limit: int = 200) -> dict:
    """Round 9: one chronological judge timeline merging journal
    changes, alerts, elf actions and daily cost points. Filters:
    ?app= substring, ?kind= journal|alert|action|cost. Real records
    only, newest first, capped so the page stays light on a phone."""
    events = []
    for r in journal_records(500):
        for c in r.get("changes") or []:
            events.append({"at": r.get("at"), "kind": "journal",
                           "text": c})
        for x in r.get("actions") or []:
            events.append({
                "at": r.get("at"), "kind": "action",
                "text": f"elf {x.get('result')} {x.get('app')}/{x.get('id')} "
                        f"idle {x.get('idle_seconds')}s saves "
                        f"${x.get('saves_month')}/month"})
        if r.get("gap_seconds"):
            events.append({"at": r.get("at"), "kind": "journal",
                           "text": f"patrol gap {r['gap_seconds']}s "
                                   f"(Sprite asleep) catch-up"})
        if r.get("error"):
            events.append({"at": r.get("at"), "kind": "journal",
                           "text": f"patrol failed "
                                   f"({r['error'].get('kind')}): "
                                   f"{r['error'].get('text')}"})
    for a in reversed(recent_alerts(500)):
        events.append({"at": a.get("at"), "kind": "alert",
                       "text": f"[{a.get('kind')}] {a.get('text')}"})
    for d in cost_history():
        events.append({"at": d.get("at"), "kind": "cost",
                       "text": f"daily run-rate {d['day']}: "
                               f"${d['total_month']:.2f}/month "
                               f"({d['apps']} app(s), {d['machines']} "
                               f"machine(s))"})
    # Journal change lines are also alerts; keep both kinds but drop
    # exact same-second duplicates so the timeline does not stutter.
    seen, unique = set(), []
    for e in events:
        k = (e["at"], e["text"].split("] ", 1)[-1])
        # Dedupe journal/alert twins only in the unfiltered view; a
        # kind=alert filter must still show every alert.
        if k in seen and e["kind"] == "alert" and not kind:
            continue
        seen.add(k)
        unique.append(e)
    if app:
        unique = [e for e in unique if app.lower() in e["text"].lower()]
    if kind:
        unique = [e for e in unique if e["kind"] == kind]
    unique.sort(key=lambda e: e["at"] or "", reverse=True)
    apps = sorted({a["name"] for a in
                   (load_snapshot().get("fleet") or [])})
    return {"generated_at": now_iso(), "read_only": True,
            "filter": {"app": app, "kind": kind},
            "apps": apps, "kinds": ["journal", "alert", "action", "cost"],
            "total_matching": len(unique),
            "events": unique[:max(1, min(limit, 500))],
            "note": "merged from the Sprite journal, alerts file and "
                    "daily cost history; newest first"}


def rate_limited(client_ip: str, path: str) -> bool:
    """Round 9 resilience: per-IP sliding-window limit on the heavy
    read-only endpoints (what-if/export/timeline), so public traffic
    cannot spam compute or the journal. Returns True if rejected."""
    if not path.startswith(("/api/whatif", "/api/export", "/api/timeline",
                            "/whatif", "/timeline")):
        return False
    now = time.time()
    with _RATE_LOCK:
        hits = [t for t in _RATE_HITS.get(client_ip, []) if now - t < 60]
        if len(hits) >= RATE_LIMIT_PER_MIN:
            _RATE_HITS[client_ip] = hits
            _RATE_REJECTED["count"] += 1
            return True
        hits.append(now)
        _RATE_HITS[client_ip] = hits
        if len(_RATE_HITS) > 10000:  # bound memory under address churn
            _RATE_HITS.clear()
        return False


def export_bundle(record: dict) -> dict:
    """Round 8: public judge export — journal/alerts/costs, no secrets.

    Only fields already shown on the public dashboard are included;
    tokens never enter the Sprite and are not in any of these records.
    """
    journal = [{k: r.get(k) for k in
                ("at", "source", "changes", "gap_seconds", "error")}
               for r in journal_records(500)]
    return {"generated_at": now_iso(), "read_only": True,
            "note": "same data as the public dashboard; no tokens/secrets",
            "fleet": record.get("fleet", []),
            "costs": fleet_costs(record.get("fleet", [])),
            "daily_costs": cost_history(),
            "journal": journal,
            "alerts": list(reversed(recent_alerts(500))),
            "policy": load_policy(),
            "forecast": record.get("forecast"),
            "budget": record.get("budget") or budget_guard(
                record.get("fleet", []), record.get("forecast")),
            "timeline": timeline(limit=100),
            "whatif": whatif(record.get("fleet", []))}


def csv_safe(value):
    """Round 11: neutralise spreadsheet formula injection in exports.
    Journal/alert text is partly fleet-controlled (app/machine names),
    so a cell starting with = + - @ must never execute as a formula
    when a judge opens the CSV."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@",
                                                 "\t", "\r"):
        return "'" + value
    return value


def export_csv(kind: str, record: dict) -> bytes:
    buf = io.StringIO()
    raw = csv.writer(buf)

    class _SafeWriter:
        def writerow(self, row):
            raw.writerow([csv_safe(v) for v in row])
    w = _SafeWriter()
    if kind == "journal":
        w.writerow(["at", "source", "gap_seconds", "change"])
        for r in journal_records(500):
            for change in (r.get("changes") or [""]):
                w.writerow([r.get("at"), r.get("source"),
                            r.get("gap_seconds") or "", change])
    elif kind == "alerts":
        w.writerow(["at", "kind", "text"])
        for a in reversed(recent_alerts(500)):
            w.writerow([a.get("at"), a.get("kind"), a.get("text")])
    elif kind == "costs":
        w.writerow(["app", "id", "state", "region", "size",
                    "started_month", "stopped_month", "current_month"])
        for c in fleet_costs(record.get("fleet", []))["per_machine"]:
            w.writerow([c["app"], c["id"], c["state"], c["region"],
                        c["size"], c["started_month"], c["stopped_month"],
                        c["current_month"]])
        w.writerow([])
        w.writerow(["day", "run_rate_month", "apps", "machines"])
        for d in cost_history():
            w.writerow([d["day"], d["total_month"], d["apps"],
                        d["machines"]])
    else:
        raise ValueError(kind)
    return buf.getvalue().encode()


def brief(fleet: list[dict], changes: list[str], source: str,
          traffic: dict | None = None,
          idle: list[dict] | None = None,
          actions: list[dict] | None = None,
          alerts: list[dict] | None = None,
          health: dict | None = None,
          anomaly_list: list[dict] | None = None,
          policy: dict | None = None,
          forecast: dict | None = None,
          quiet_held: list[dict] | None = None,
          budget: dict | None = None) -> str:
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
            f"no state change for {x['idle_seconds']}s (threshold "
            f"{(policy or load_policy())['idle_seconds']}s); "
            f"stopping saves ${x['saves_month']}/month.")
    for x in quiet_held or []:
        lines.append(
            f"Quiet hours: holding stop request for {x['app']}/{x['id']} "
            f"(idle {x['idle_seconds']}s, would save "
            f"${x['saves_month']}/month) until quiet hours end.")
    for x in actions or []:
        lines.append(f"Action: elf {x['result']} {x['app']}/{x['id']} "
                     f"(mode {(policy or load_policy())['action_mode']}, "
                     f"allowlist {(policy or load_policy())['allow_apps']}).")
    if policy:
        lines.append(
            f"Policy [{policy['fingerprint']}] ({policy['source']}): "
            f"idle>={policy['idle_seconds']}s, allowlist {policy['allow_apps']}, "
            f"min saving ${policy['min_saving_month']:.2f}/month, quiet hours "
            f"{policy['quiet_hours_utc']}, budget "
            f"${policy.get('budget_month', 0):.2f}/month, mode "
            f"{policy['action_mode']}.")
    if forecast:
        sc = forecast["scenarios"]
        lines.append(
            f"Forecast {forecast['month']} (confidence {forecast['confidence']}, "
            f"{forecast['journal_patrols']} patrols over "
            f"{forecast['journal_span_hours']}h): accrued observed "
            f"${forecast['accrued_observed_month']:.4f}, remaining "
            f"{forecast['remaining_days']}d; month total stay "
            f"${sc['stay']['projected_month_total']:.2f}, idle-stop "
            f"${sc['idle_stop']['projected_month_total']:.2f} (saves "
            f"${sc['idle_stop']['saves_month']:.2f}/month), rightsize "
            f"${sc['rightsize']['projected_month_total']:.2f} (saves "
            f"${sc['rightsize']['saves_month']:.2f}/month), trend "
            f"${sc['trend']['projected_month_total']:.2f} (slope "
            f"${forecast['trend_slope_month_per_day']:.2f}/month/day). "
            f"Pre-journal month cost excluded, see /api/forecast.")
    if budget and budget.get("enabled"):
        top = budget["recommendations"][0] if budget["recommendations"] else {}
        lines.append(
            f"Budget guard [{budget['level']}]: run-rate "
            f"${budget['run_rate_month']:.2f}/month = "
            f"{budget['run_rate_pct_of_budget']:.0f}% of "
            f"${budget['budget_month']:.2f}/month budget; forecast stay "
            f"${budget['forecast_stay_month_total']} month total = "
            f"{budget['forecast_pct_of_budget']}% of budget; headroom "
            f"${budget['headroom_month']:.2f}/month"
            + (f"; next threshold {budget['next_threshold_pct']}% at "
               f"${budget['next_threshold_at_month']:.2f}/month"
               if budget.get("next_threshold_pct") else
               "; all thresholds crossed")
            + f". Top recommendation: {top.get('action')} saves "
              f"${top.get('saves_month', 0):.2f}/month.")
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



def _patrol_once(force_demo: bool = False) -> dict:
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
        append_journal(record)
        shown = {**record, "fleet": fleet, "traffic": previous.get("traffic", {}),
                 "idle": [], "actions": [],
                 "savings_report": previous.get("savings_report") or savings_report()}
        shown["anomalies"] = anomalies(fleet)
        shown["policy"] = load_policy()
        shown["forecast"] = cost_forecast(fleet, idle=[])
        shown["budget"] = budget_guard(fleet, shown["forecast"],
                                       shown["policy"], [])
        shown["brief"] = brief(fleet, changes, source, shown["traffic"], [], [],
                               recent_alerts(), health, shown["anomalies"],
                               policy=shown["policy"], forecast=shown["forecast"],
                               budget=shown["budget"])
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
    policy = load_policy()
    policy_change = journal_policy_change(policy)
    if policy_change:
        changes = changes + [policy_change]
    traffic = probe_traffic(fleet, previous) if gateway else {}
    idle = idle_candidates(fleet, traffic=traffic, policy=policy) if gateway else []
    # Round 8: quiet hours proven live — journal what is being held.
    quiet_held = []
    if gateway and in_quiet_hours(policy):
        quiet_held = idle_candidates(fleet, traffic=traffic, policy=policy,
                                     ignore_quiet=True)
        for x in quiet_held:
            changes = changes + [
                f"quiet hours: holding stop request for "
                f"{x['app']}/{x['id']} idle {x['idle_seconds']}s "
                f"(would save ${x['saves_month']}/month)"]
    actions = []
    for x in idle:
        if policy["action_mode"] == "armed":
            actions.append({**x, **stop_machine(gateway, x["app"], x["id"])})
        else:
            actions.append({**x, "result": "would-stop (dry-run)"})
    forecast = cost_forecast(
        fleet, journal_records(500) + [{"at": now_iso(), "fleet": fleet}],
        idle=idle)
    budget = budget_guard(fleet, forecast, policy, idle)
    budget_change = journal_budget_change(budget)
    if budget_change:
        changes = changes + [budget_change]
    alerts = make_alerts(changes, actions)
    report = maybe_weekly_report() if gateway else None
    anomaly_list = anomalies(fleet, journal_records() + [{"changes": changes, "fleet": fleet}])
    record = {"at": now_iso(), "source": source, "fleet": fleet,
              "savings_report": report or savings_report(),
              "changes": changes, "idle": idle, "quiet_held": quiet_held,
              "actions": actions, "traffic": traffic,
              "alerts": recent_alerts(), "health": health,
              "gap_seconds": gap, "anomalies": anomaly_list,
              "policy": policy, "forecast": forecast, "budget": budget}
    append_journal(record)
    _tmp = SNAPSHOT.with_suffix(".tmp")
    _tmp.write_text(json.dumps(record, indent=2))
    _tmp.replace(SNAPSHOT)  # atomic: concurrent readers never see torn JSON
    record["brief"] = brief(fleet, changes, source, traffic, idle, actions,
                            recent_alerts(), health, anomaly_list,
                            policy=policy, forecast=forecast,
                            quiet_held=quiet_held, budget=budget)
    record["costs"] = fleet_costs(fleet)
    return record


def patrol(force_demo: bool = False) -> dict:
    """Round 9 resilience: scheduler + stale-request patrols are
    serialized, so concurrent triggers cannot double-journal or race
    the snapshot. Readers keep serving the last snapshot meanwhile."""
    with PATROL_LOCK:
        return _patrol_once(force_demo)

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
            f'aria-label="Fleet run-rate chart: peak ${hi:.2f} per month, '
            f'low ${lo:.2f}, now ${vals[-1]:.2f}, {len(pts)} patrols" '
            f'class=chart>'
            f'<polyline points="{line}" fill="none" stroke="#14532d" stroke-width="3"/>'
            f'{dots}'
            f'<text x="{pad}" y="18" font-size="15" fill="#7a1020">peak ${hi:.2f}/month</text>'
            f'<text x="{pad}" y="{h - 8}" font-size="15" fill="#14532d">low ${lo:.2f}/month</text>'
            f'<text x="{w - pad}" y="18" font-size="15" text-anchor="end" fill="#33241a">'
            f'now ${vals[-1]:.2f}/month · {len(pts)} patrols</text></svg>')



NAV = ("<a class=skip href='#main'>Skip to content</a>"
       "<nav class=nav aria-label='Elf pages'>"
       "<a href='/'>Dashboard</a><a href='/try'>Try the elf</a>"
       "<a href='/report'>Savings report</a><a href='/policy'>Policy</a>"
       "<a href='/whatif'>What-if</a><a href='/budget'>Budget</a>"
       "<a href='/timeline'>Timeline</a><a href='/history'>History</a>"
       "<a href='/status'>Status</a><a href='/doctor'>Doctor</a>"
       "<a href='/verify'>Verify</a><a href='/api'>API</a>"
       "<a href='/api/alerts.xml'>Alerts feed</a></nav>")
PAGE_CSS = ("*{box-sizing:border-box;font-variant-numeric:tabular-nums}"
            "code{overflow-wrap:anywhere}"
            "body{font-family:Georgia,serif;"
            "background:#fff8e7;color:#33241a;padding:1rem;max-width:860px;"
            "margin:auto;line-height:1.45}h1{color:#7a1020;font-size:clamp(1.4rem,6vw,2.2rem)}"
            "h2{color:#14532d;border-bottom:4px dotted #b91c1c;padding-bottom:.2rem}"
            ".nav{display:flex;flex-wrap:wrap;gap:.5rem;margin:.8rem 0}"
            ".nav a{background:#14532d;color:#fff8e7;text-decoration:none;"
            "padding:.65rem .9rem;border-radius:999px;border:3px dashed #facc15;"
            "font-weight:bold}button{min-height:52px;padding:.7rem 1rem;margin:.25rem;"
            "border-radius:12px;border:3px solid #14532d;background:#7a1020;"
            "color:#facc15;font:inherit;font-weight:bold;cursor:pointer}"
            ".chart{background:#fff8e7;border:3px dashed #14532d;border-radius:10px}"
            ".big{font-size:1.3rem}.statusgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:.7rem}"
            ".stat{border:3px dashed #14532d;border-radius:14px;padding:.8rem;background:#fff}"
            ".stat b{display:block;font-size:1.35rem;color:#7a1020}"
            "pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#14532d;"
            "color:#fff8e7;padding:1rem;border-radius:10px}li{overflow-wrap:anywhere;margin:.3rem 0}"
            ".skip{position:absolute;left:-9999px;top:0;background:#7a1020;"
            "color:#fff8e7;padding:.7rem 1rem;z-index:9;font-weight:bold}"
            ".skip:focus{left:0}"
            "a:focus-visible,button:focus-visible{outline:4px solid #b91c1c;"
            "outline-offset:3px;border-radius:6px}"
            "@media(prefers-reduced-motion:reduce){*{transition:none!important;"
            "animation:none!important}}"
            "@media(max-width:560px){.nav a{flex:1 1 42%;text-align:center}"
            "button{width:100%;margin:.3rem 0}}")

ELF_CSS = PAGE_CSS + '*{box-sizing:border-box;font-variant-numeric:tabular-nums}\nbody.dash{font-family:Georgia,serif;color:#fff8e7;margin:0;padding:1rem;background:repeating-linear-gradient(0deg,#7a1020 0 34px,#facc15 34px 40px,#14532d 40px 74px,#38bdf8 74px 80px,#b91c1c 80px 114px,#fff8e7 114px 120px)}\n.card{background:#fff8e7;color:#33241a;border:8px solid #14532d;outline:5px dashed #b91c1c;\noutline-offset:-16px;border-radius:22px;padding:1.4rem;max-width:900px;margin:auto;\nbox-shadow:0 14px 44px #000a}\n.zig{height:20px;background:linear-gradient(135deg,#facc15 25%,transparent 25%) -10px 0/20px 20px,linear-gradient(225deg,#facc15 25%,transparent 25%) -10px 0/20px 20px;margin:.6rem 0}\nh1{margin:.2rem 0;font-size:clamp(1.5rem,6vw,2.4rem);color:#7a1020;\ntext-shadow:2px 2px 0 #facc15,-1px -1px 0 #38bdf8}\nh2{color:#14532d;border-bottom:4px dotted #b91c1c;padding-bottom:.2rem}\n.src{font-style:italic} .badge{display:inline-flex;gap:.4rem;align-items:center;\nbackground:#7a1020;color:#facc15;border:3px dashed #facc15;border-radius:999px;\npadding:.35rem .8rem;font-weight:bold;max-width:100%;overflow-wrap:anywhere}\n.tbl{overflow-x:auto} table{width:100%;border-collapse:collapse;min-width:560px}\ntd,th{border-bottom:2px dotted #b91c1c;padding:.45rem;text-align:left;overflow-wrap:anywhere}\npre{white-space:pre-wrap;overflow-wrap:anywhere;background:#14532d;color:#fff8e7;\npadding:1rem;border-radius:10px;border:4px dashed #facc15}\nli{overflow-wrap:anywhere;margin:.25rem 0}\n.nav{display:flex;flex-wrap:wrap;gap:.5rem;margin:.8rem 0}\n.nav a{background:#14532d;color:#fff8e7;text-decoration:none;padding:.65rem .9rem;border-radius:999px;border:3px dashed #facc15;font-weight:bold}\n.skip{position:absolute;left:-9999px;top:0;background:#7a1020;color:#fff8e7;padding:.7rem 1rem;z-index:9;font-weight:bold}\n.skip:focus{left:0} a:focus-visible,button:focus-visible{outline:4px solid #b91c1c;outline-offset:3px}\n@media(max-width:560px){.nav a{flex:1 1 42%;text-align:center} .card{padding:1rem}}'
TRY_JS = ("document.querySelectorAll('button[data-url]').forEach(b=>"
          "b.addEventListener('click',async()=>{const o=document.getElementById('out');"
          "o.textContent='Asking the elf...';try{const r=await fetch(b.dataset.url);"
          "o.textContent=(await r.text()).slice(0,6000);}catch(e){"
          "o.textContent='Elf unreachable: '+e;}}));\n")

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
    policy = record.get("policy") or load_policy()
    forecast = record.get("forecast") or cost_forecast(record.get("fleet", []), idle=record.get("idle"))
    sc = forecast["scenarios"]
    forecast_html = (
        f"<ul><li>Month <b>{forecast['month']}</b> · confidence "
        f"<b>{html.escape(forecast['confidence'])}</b> · "
        f"{forecast['journal_patrols']} patrols over {forecast['journal_span_hours']}h</li>"
        f"<li>Accrued (observed journal window only): <b>${forecast['accrued_observed_month']:.4f}</b>; "
        f"remaining {forecast['remaining_days']} days</li>"
        f"<li>Stay: <b>${sc['stay']['projected_month_total']:.2f}</b> month total "
        f"(run-rate ${sc['stay']['run_rate_month']:.2f}/month)</li>"
        f"<li>Idle-stop: <b>${sc['idle_stop']['projected_month_total']:.2f}</b> "
        f"(saves ${sc['idle_stop']['saves_month']:.2f}/month)</li>"
        f"<li>Rightsize: <b>${sc['rightsize']['projected_month_total']:.2f}</b> "
        f"(saves ${sc['rightsize']['saves_month']:.2f}/month)</li>"
        f"<li>Trend: <b>${sc['trend']['projected_month_total']:.2f}</b> "
        f"(slope ${forecast['trend_slope_month_per_day']:.2f}/month/day)</li></ul>"
        f"<p class=src>Assumptions: " + "; ".join(html.escape(a) for a in forecast["assumptions"])
        + ". <a href='/api/forecast'>JSON</a></p>")
    policy_html = (
        f"<ul><li>Fingerprint <b>{policy['fingerprint']}</b> · {html.escape(policy['source'])}</li>"
        f"<li>Idle threshold <b>{policy['idle_seconds']}s</b> · allowlist "
        f"<b>{html.escape(str(policy['allow_apps']))}</b> (policy can only narrow the env allowlist)</li>"
        f"<li>Minimum worthwhile saving <b>${policy['min_saving_month']:.2f}/month</b> · "
        f"quiet hours UTC <b>{html.escape(str(policy['quiet_hours_utc']))}</b> · "
        f"mode <b>{policy['action_mode']}</b></li></ul>"
        f"<p class=src>Read-only for the public: <a href='/policy'>policy page</a> · "
        f"<a href='/api/policy'>JSON</a>. Changes are journaled.</p>")
    budget = record.get("budget") or budget_guard(
        record.get("fleet", []), forecast, policy, record.get("idle"))
    if budget.get("enabled"):
        brecs = "".join(
            f"<li>{html.escape(r['action'])} — saves "
            f"${r['saves_month']:.2f}/month</li>"
            for r in budget["recommendations"])
        budget_html = (
            f"<p>Level <b>[{html.escape(budget['level'])}]</b> · run-rate "
            f"<b>${budget['run_rate_month']:.2f}/month</b> = "
            f"<b>{budget['run_rate_pct_of_budget']:.0f}%</b> of "
            f"<b>${budget['budget_month']:.2f}/month</b> budget · forecast "
            f"stay ${budget['forecast_stay_month_total']} = "
            f"{budget['forecast_pct_of_budget']}% · headroom "
            f"<b>${budget['headroom_month']:.2f}/month</b> · thresholds "
            f"crossed {budget['thresholds_crossed_pct'] or 'none'}"
            + (f" · next {budget['next_threshold_pct']}% at "
               f"${budget['next_threshold_at_month']:.2f}/month"
               if budget.get("next_threshold_pct") else "")
            + f"</p><ul>{brecs}</ul>"
            f"<p class=src>Staged warnings at 50/80/100%, journaled only "
            f"on level change. <a href='/budget'>budget page</a> · "
            f"<a href='/api/budget'>JSON</a> · "
            f"<a href='/timeline'>timeline</a></p>")
    else:
        budget_html = "<p>Budget guard disabled (budget_month 0).</p>"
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
<title>North Pole Ops Elf</title><link rel=stylesheet href=/assets/elf.css></head><body class=dash><main class=card id=main tabindex=-1>
<h1>{SVG_TREE} North Pole Ops Elf {SVG_SOCK}</h1>
<div class=zig></div>
{NAV}
<p class=src>Personal agent living on a Fly.io Sprite · source: {record['source']} · {record['at']}</p>
<p>{badge}</p>
<pre>{html.escape(record['brief'])}</pre>
<h2>End-of-month forecast</h2>{forecast_html}
<h2>Budget guard (50/80/100%)</h2>{budget_html}
<h2>Savings policy</h2>{policy_html}
<h2>Elf health (reliability)</h2>{health_html}
<h2>Anomalies (cost/state, with dollars)</h2><ul>{anomaly_items}</ul>
<h2>Traffic (all apps, confidence-labelled)</h2><ul>{traffic_rows}</ul>
<h2>Savings</h2>{savings_html}
<h2>Alerts</h2><ul>{alert_items}</ul>
<h2>Idle action (mode {policy['action_mode']}, allowlist {html.escape(str(policy['allow_apps']))})</h2>
<ul>{action_items}</ul>
<h2>Fleet — run-rate ${costs['total_month']:.2f}/month</h2>
<p class=src>{PRICE_SOURCE}; excludes egress/snapshots.</p>
<div class=tbl><table><caption>Fleet machines and monthly cost</caption><tr><th scope=col>App</th><th scope=col>Machine</th><th scope=col>State</th><th scope=col>Region</th><th scope=col>Size &amp; cost</th></tr>{rows}</table></div>
<h2>Since last patrol</h2><ul>{changes}</ul>
<div class=zig></div>
<p>Token stays in the Sprites connector. This elf never sees it. Stopping is allowlist-only, dry-run by default, and journaled.</p>
</main></body></html>"""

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


# Round 11 security audit: exact routes only (prefix matching let
# /healthzXYZ and /api/briefXYZ through and served the dashboard for
# unknown paths), security headers on every response, constant-time
# token compare, no token-in-query-string, capped POST bodies, and
# validated numeric params (limit=abc used to crash the handler).
SECURITY_HEADERS = (
    ("Content-Security-Policy",
     "default-src 'self'; script-src 'self'; "
     "style-src 'self'; img-src 'self' data:; "
     "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
     "form-action 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
)
GET_ROUTES = {
    "/", "/healthz", "/policy", "/budget", "/timeline", "/whatif",
    "/report", "/try", "/history", "/status", "/api", "/doctor", "/verify", "/card.svg",
    "/api/openapi.json",
    "/assets/elf.css", "/assets/try.js", "/api/status",
    "/api/brief", "/api/health", "/api/forecast", "/api/policy",
    "/api/budget", "/api/timeline", "/api/whatif", "/api/export.json",
    "/api/history", "/api/alerts.xml", "/api/report", "/api/costs",
    "/api/export/journal.csv", "/api/export/alerts.csv",
    "/api/export/costs.csv", "/api/doctor", "/api/verify",
}
READ_ONLY_POST_ROUTES = {
    "/api/policy", "/policy", "/api/whatif", "/whatif", "/api/export",
    "/api/budget", "/budget", "/api/timeline", "/timeline",
}
MAX_POST_BYTES = 16384


def safe_limit(raw, default=200, lo=1, hi=500) -> int:
    try:
        return max(lo, min(int(raw), hi))
    except (TypeError, ValueError):
        return default



ROUTE_DOCS = {
    "/": "Sweater dashboard (HTML)", "/healthz": "Liveness, never cached",
    "/policy": "Savings policy page (read-only)",
    "/budget": "Budget guard page", "/timeline": "Judge timeline page",
    "/whatif": "What-if simulator page", "/report": "Savings report page",
    "/try": "Read-only try-it page", "/history": "History page",
    "/status": "One-screen status page", "/api": "API index page",
    "/assets/elf.css": "Stylesheet", "/assets/try.js": "Try-it script",
    "/api/status": "Status summary JSON",
    "/api/brief": "Latest patrol brief + fleet + costs JSON",
    "/api/health": "Elf health, anomalies, rate limit JSON",
    "/api/forecast": "Month-end cost forecast JSON",
    "/api/policy": "Savings policy JSON (read-only)",
    "/api/budget": "Budget guard JSON",
    "/api/timeline": "Timeline JSON (?app= ?kind= ?limit=)",
    "/api/whatif": "What-if scenarios JSON (?action= ?app= ?id=)",
    "/api/export.json": "Full export bundle JSON",
    "/api/history": "Last 20 patrols JSON",
    "/api/alerts.xml": "Alerts Atom feed",
    "/api/report": "Weekly savings report JSON",
    "/api/costs": "Daily cost run-rate JSON",
    "/api/export/journal.csv": "Journal CSV",
    "/api/export/alerts.csv": "Alerts CSV",
    "/api/export/costs.csv": "Costs CSV",
    "/api/openapi.json": "This OpenAPI 3.1 description",
    "/doctor": "Self-diagnosis page", "/api/doctor": "Self-diagnosis JSON",
    "/verify": "Journal integrity page",
    "/api/verify": "Journal hash-chain verification JSON",
    "/card.svg": "Dynamic share card SVG from live numbers",
}


def openapi_spec() -> dict:
    """Round 13: machine-readable API description generated from the
    exact route table, so docs can never drift from what is served.
    A test asserts spec paths == GET_ROUTES."""
    paths = {}
    for route in sorted(GET_ROUTES):
        ctype = ("text/html" if route in ("/", "/policy", "/budget",
                 "/timeline", "/whatif", "/report", "/try", "/history",
                 "/status", "/api", "/doctor", "/verify")
                 else "image/svg+xml" if route.endswith(".svg")
                 else "text/css" if route.endswith(".css")
                 else "text/javascript" if route.endswith(".js")
                 else "text/csv" if route.endswith(".csv")
                 else "application/atom+xml" if route.endswith(".xml")
                 else "application/json")
        paths[route] = {"get": {
            "summary": ROUTE_DOCS.get(route, route),
            "responses": {"200": {"description": "OK", "content": {
                ctype: {"schema": {"type": "object"}}}},
                "404": {"description": "No such elf route"},
                "429": {"description": "Heavy-endpoint rate limit"}}}}
    return {"openapi": "3.1.0",
            "info": {"title": "North Pole Ops Elf API", "version": "14",
                     "description": "Read-only public API of the elf on "
                     "its Fly.io Sprite. Nothing here can stop, delete, "
                     "or change anything; the only action endpoint is "
                     "token-gated, allowlist-only, and off by default."},
            "paths": paths}


def status_summary(record):
    """One-screen public status: is the elf awake, what does the fleet
    cost, is anything wrong. Derived only from the last patrol record."""
    fleet = record.get("fleet", [])
    machines = [m for a in fleet for m in a.get("machines", [])]
    health = load_health()
    budget = record.get("budget") or {}
    at = record.get("at") or ""
    age = None
    try:
        age = max(0, int((datetime.now(timezone.utc)
                          - datetime.fromisoformat(at.replace("Z", "+00:00"))
                          ).total_seconds()))
    except Exception:
        pass
    return {
        "agent": "North Pole Ops Elf", "round": 14,
        "source": record.get("source"), "last_patrol_at": at,
        "last_patrol_age_seconds": age,
        "apps": len(fleet), "machines": len(machines),
        "started": sum(1 for m in machines if m.get("state") == "started"),
        "run_rate_month": fleet_costs(fleet)["total_month"],
        "budget_level": budget.get("level"),
        "anomalies": len(anomalies(fleet)),
        "consecutive_failures": health.get("consecutive_failures", 0),
        "last_error": (health.get("last_error") or {}).get("kind"),
        "coverage": patrol_coverage(),
        "journal_archive": (json.loads(ARCHIVE.read_text())
                            if ARCHIVE.exists() else None),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "NorthPoleOpsElf"
    sys_version = ""

    def route(self) -> str:
        return urllib.parse.urlparse(self.path).path

    def send_security_headers(self):
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)

    def send_error_json(self, status: int, message: str, extra=()):
        body = json.dumps({"error": message}).encode()
        self.send_response(status)
        self.send_security_headers()
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if getattr(self, "_head_only", False):
            return
        self.wfile.write(body)

    def send_body(self, body: bytes, ctype: str, cache_age=None):
        """Round 10: ETag/304 + gzip + honest cache headers."""
        etag = etag_for(body)
        cacheable = self.route() != "/healthz"
        if cacheable and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_security_headers()
            self.send_header("ETag", etag)
            self.send_header("Cache-Control",
                             f"public, max-age={RESPONSE_CACHE_SECONDS}, "
                             "stale-while-revalidate=60")
            self.end_headers(); return
        encoding = None
        if "gzip" in self.headers.get("Accept-Encoding", "") \
                and len(body) > 512:
            body = gzip.compress(body, compresslevel=6)
            encoding = "gzip"
        self.send_response(200)
        self.send_security_headers()
        self.send_header("Content-Type", ctype)
        if cacheable:
            self.send_header("ETag", etag)
            self.send_header("Cache-Control",
                             f"public, max-age={RESPONSE_CACHE_SECONDS}, "
                             "stale-while-revalidate=60")
            self.send_header("X-Elf-Cache",
                             "hit" if cache_age is not None else "miss")
            self.send_header("Age", str(int(cache_age or 0)))
        else:
            self.send_header("Cache-Control", "no-store")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if getattr(self, "_head_only", False):
            return
        self.wfile.write(body)

    def do_HEAD(self):
        self._head_only = True
        self.do_GET()

    def _method_not_allowed(self):
        self.send_error_json(405, "method not allowed",
                             extra=(("Allow", "GET, HEAD, POST"),))

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_OPTIONS = _method_not_allowed

    def do_GET(self):
        # Sprite http exposure is authenticated; ELF_TOKEN adds a second
        # lock when the dashboard is ever exposed more widely.
        if self.route() not in GET_ROUTES:
            self.send_error_json(404, "no such elf route")
            return
        # Token only via header (query strings leak into logs/history),
        # compared in constant time.
        if ELF_TOKEN and self.route() != "/healthz":
            given = self.headers.get("X-Elf-Token", "")
            if not hmac.compare_digest(given, ELF_TOKEN):
                self.send_error_json(401, "elf token required")
                return
        if rate_limited(self.client_address[0], self.route()):
            self.send_error_json(
                429, "rate limited: heavy read-only endpoints are "
                f"capped at {RATE_LIMIT_PER_MIN} per IP per minute",
                extra=(("Retry-After", "60"),))
            return
        if self.route() != "/healthz":
            hit = cache_get(self.path)
            if hit:
                body, ctype, age = hit
                self.send_body(body, ctype, cache_age=age)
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
                                    record.get("anomalies"),
                                    policy=record.get("policy") or load_policy(),
                                    forecast=record.get("forecast") or cost_forecast(
                                        record.get("fleet", []), idle=record.get("idle")),
                                    quiet_held=record.get("quiet_held"),
                                    budget=record.get("budget"))
        if self.route() == "/api/brief":
            body, ctype = json.dumps(
                {**{k: record.get(k) for k in ("at", "source", "fleet", "changes", "brief", "idle", "quiet_held", "actions", "alerts", "traffic", "health", "anomalies", "gap_seconds", "policy", "forecast", "budget")},
                 "costs": fleet_costs(record.get("fleet", [])),
                 "savings_report": {k: (record.get("savings_report") or {}).get(k)
                                    for k in ("generated_at", "window_days", "patrols",
                                              "run_rate_peak_month", "run_rate_now_month",
                                              "realized_saving_month")}},
                indent=2).encode(), "application/json"
        elif self.route() == "/api/health":
            body, ctype = json.dumps(
                {"health": load_health(), "gap_threshold_seconds": GAP_SECONDS,
                 "retry_attempts": RETRY_ATTEMPTS,
                 "anomalies": anomalies(record.get("fleet", [])),
                 "rate_limit": {"heavy_endpoints_per_ip_per_min":
                                RATE_LIMIT_PER_MIN,
                                "rejected_total": _RATE_REJECTED["count"]},
                 "budget": record.get("budget")},
                indent=2).encode(), "application/json"
        elif self.route() == "/api/forecast":
            body, ctype = json.dumps(
                record.get("forecast") or cost_forecast(
                    record.get("fleet", []), idle=record.get("idle")),
                indent=2).encode(), "application/json"
        elif self.route() == "/api/policy":
            hist = []
            try:
                hist = [json.loads(x) for x in
                        POLICY_HISTORY.read_text().strip().splitlines()[-20:]][::-1]
            except Exception:
                pass
            body, ctype = json.dumps(
                {"policy": load_policy(), "read_only": True,
                 "quiet_now": in_quiet_hours(load_policy()),
                 "history": hist}, indent=2).encode(), "application/json"
        elif self.route() == "/policy":
            pol = load_policy()
            hist_rows = "".join(
                f"<li><b>{html.escape(str(h.get('at')))}</b> [{html.escape(str(h.get('fingerprint')))}] "
                f"idle&gt;={h.get('idle_seconds')}s allowlist {html.escape(str(h.get('allow_apps')))} "
                f"min ${h.get('min_saving_month')}/month quiet {html.escape(str(h.get('quiet_hours_utc')))} "
                f"mode {html.escape(str(h.get('action_mode')))}</li>"
                for h in [json.loads(x) for x in
                          POLICY_HISTORY.read_text().strip().splitlines()[-20:]][::-1]
                ) if POLICY_HISTORY.exists() else ""
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf savings policy</title><link rel=stylesheet href=/assets/elf.css>"
                    f"</head><body>{NAV}<main id=main tabindex=-1><h1>North Pole Ops Elf — savings policy</h1>"
                    f"<p>Read-only for the public. The owner edits <code>policy.json</code> "
                    f"on the Sprite; every change is journaled below. A policy can only "
                    f"<b>narrow</b> the env allowlist, never widen it, and can only "
                    f"de-escalate armed to dry-run.</p>"
                    f"<pre>{html.escape(json.dumps(pol, indent=2))}</pre>"
                    f"<h2>Policy change journal</h2><ul>{hist_rows or '<li>no policy recorded yet</li>'}</ul>"
                    f"<p><a href='/api/policy'>JSON</a> · <a href='/api/forecast'>forecast JSON</a> · "
                    f"<a href='/'>dashboard</a></p></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/api/budget":
            body, ctype = json.dumps(
                record.get("budget") or budget_guard(
                    record.get("fleet", []), record.get("forecast"),
                    record.get("policy"), record.get("idle")),
                indent=2).encode(), "application/json"
        elif self.route() == "/budget":
            b = record.get("budget") or budget_guard(
                record.get("fleet", []), record.get("forecast"),
                record.get("policy"), record.get("idle"))
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf budget guard</title><link rel=stylesheet href=/assets/elf.css>"
                    f"</head><body>{NAV}<main id=main tabindex=-1><h1>Budget guard — staged 50/80/100%</h1>"
                    f"<p>Level <b>[{html.escape(str(b.get('level')))}]</b> · "
                    f"run-rate <b>${b.get('run_rate_month')}/month</b> vs "
                    f"budget <b>${b.get('budget_month')}/month</b> "
                    f"({b.get('pct_of_budget')}% of budget) · headroom "
                    f"<b>${b.get('headroom_month')}/month</b></p>"
                    f"<pre>{html.escape(json.dumps(b, indent=2))}</pre>"
                    f"<p><a href='/api/budget'>JSON</a> · "
                    f"<a href='/timeline'>timeline</a> · "
                    f"<a href='/'>dashboard</a></p></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/api/timeline":
            q = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            body, ctype = json.dumps(timeline(
                app=(q.get("app") or [None])[0],
                kind=(q.get("kind") or [None])[0],
                limit=safe_limit((q.get("limit") or ["200"])[0])),
                indent=2).encode(), "application/json"
        elif self.route() == "/timeline":
            q = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            tl = timeline(app=(q.get("app") or [None])[0],
                          kind=(q.get("kind") or [None])[0])
            app_links = " · ".join(
                f"<a href='/timeline?app={html.escape(a)}'>{html.escape(a)}</a>"
                for a in tl["apps"])
            kind_links = " · ".join(
                f"<a href='/timeline?kind={k}'>{k}</a>" for k in tl["kinds"])
            rows = "".join(
                f"<li><b>{html.escape(str(e['at']))}</b> "
                f"[{html.escape(e['kind'])}] {html.escape(e['text'])}</li>"
                for e in tl["events"])
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf timeline</title><link rel=stylesheet href=/assets/elf.css>"
                    f"</head><body>{NAV}<main id=main tabindex=-1><h1>Elf timeline</h1>"
                    f"<p>Journal + alerts + actions + daily costs, newest "
                    f"first. {tl['total_matching']} matching event(s), "
                    f"filter {html.escape(str(tl['filter']))}.</p>"
                    f"<p>App: <a href='/timeline'>all</a> · {app_links}<br>"
                    f"Kind: <a href='/timeline'>all</a> · {kind_links}</p>"
                    f"<ul>{rows or '<li>no events match</li>'}</ul>"
                    f"<p><a href='/api/timeline'>JSON</a> · "
                    f"<a href='/'>dashboard</a></p></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/api/whatif":
            q = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            body, ctype = json.dumps(whatif(
                record.get("fleet", []),
                app=(q.get("app") or [None])[0],
                machine_id=(q.get("id") or [None])[0],
                action=(q.get("action") or [None])[0]),
                indent=2).encode(), "application/json"
        elif self.route() == "/whatif":
            w = whatif(record.get("fleet", []))
            rows = "".join(
                f"<li><b>{html.escape(s['action'])}</b> "
                f"{html.escape(s['app'])}/{html.escape(str(s['target']))}: "
                f"${s['current_run_rate_month']:.2f} → "
                f"${s['simulated_run_rate_month']:.2f}/month "
                f"(saves ${s['saves_month']:.2f}/month)<br>"
                f"<small>{html.escape(s['note'])}</small></li>"
                for s in w["scenarios"])
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf what-if simulator</title><link rel=stylesheet href=/assets/elf.css>"
                    f"</head><body>{NAV}<main id=main tabindex=-1><h1>What-if simulator (read-only)</h1>"
                    f"<p>Simulated from the real fleet's last patrol. "
                    f"Nothing here changes anything. Current run-rate "
                    f"<b>${w['current_run_rate_month']:.2f}/month</b>.</p>"
                    f"<p>Try: <a href='/api/whatif?action=stop'>stop scenarios</a> · "
                    f"<a href='/api/whatif?action=region'>region moves</a> · "
                    f"<a href='/api/whatif?action=rightsize'>rightsize</a> · "
                    f"<a href='/api/whatif?action=volume'>volumes</a> · "
                    f"<a href='/api/whatif'>all JSON</a></p>"
                    f"<ul>{rows or '<li>no scenarios (empty fleet)</li>'}</ul>"
                    f"<h2>Assumptions</h2><ul>"
                    + "".join(f"<li>{html.escape(x)}</li>"
                              for x in w["assumptions"])
                    + "</ul></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() in ("/api/export/journal.csv",
                              "/api/export/alerts.csv",
                              "/api/export/costs.csv"):
            kind = self.route().rsplit("/", 1)[1][:-4]
            body, ctype = export_csv(kind, record), \
                "text/csv; charset=utf-8"
        elif self.route() == "/api/export.json":
            body, ctype = json.dumps(export_bundle(record),
                                     indent=2).encode(), "application/json"
        elif self.route() == "/api/history":
            try:
                tail = JOURNAL.read_text().strip().splitlines()[-20:]
                hist = [json.loads(x) for x in tail]
            except Exception:
                hist = []
            body, ctype = json.dumps(
                [{k: h.get(k) for k in ("at", "source", "changes")} for h in hist],
                indent=2).encode(), "application/json"
        elif self.route() == "/api/alerts.xml":
            body, ctype = alerts_feed(), "application/atom+xml; charset=utf-8"
        elif self.route() == "/api/report":
            body, ctype = json.dumps(savings_report(), indent=2).encode(), \
                "application/json"
        elif self.route() == "/report":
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
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf weekly savings report</title><link rel=stylesheet href=/assets/elf.css>"
                    f"</head><body>{NAV}<main id=main tabindex=-1>"
                    f"<h1>North Pole Ops Elf — weekly savings report</h1>"
                    f"<p>Generated {r['generated_at']} · window {r['window_days']} days · "
                    f"{r['patrols']} patrols · {html.escape(r['source'])}</p>"
                    f"<p class=big>Run-rate peak <b>${r['run_rate_peak_month']}/month</b> "
                    f"→ now <b>${r['run_rate_now_month']}/month</b><br>"
                    f"Realized saving <b>${r['realized_saving_month']}/month</b></p>"
                    f"{cost_chart(r.get('points', []))}"
                    f"<h2>End-of-month forecast</h2>"
                    f"<p>Confidence {html.escape((record.get('forecast') or cost_forecast(record.get('fleet', []), idle=record.get('idle')))['confidence'])} · "
                    f"stay ${(record.get('forecast') or cost_forecast(record.get('fleet', []), idle=record.get('idle')))['scenarios']['stay']['projected_month_total']:.2f} · "
                    f"idle-stop ${(record.get('forecast') or cost_forecast(record.get('fleet', []), idle=record.get('idle')))['scenarios']['idle_stop']['projected_month_total']:.2f} · "
                    f"rightsize ${(record.get('forecast') or cost_forecast(record.get('fleet', []), idle=record.get('idle')))['scenarios']['rightsize']['projected_month_total']:.2f} · "
                    f"trend ${(record.get('forecast') or cost_forecast(record.get('fleet', []), idle=record.get('idle')))['scenarios']['trend']['projected_month_total']:.2f} "
                    f"month total. Assumptions at <a href='/api/forecast'>/api/forecast</a>.</p>"
                    f"<h2>Anomalies now</h2><ul>{anom_rows or '<li>none</li>'}</ul>"
                    f"<h2>Elf actions</h2><ul>{act or '<li>none in window</li>'}</ul>"
                    f"<h2>State changes</h2><ul>{chg or '<li>none in window</li>'}</ul>"
                    f"<p><a href='/'>dashboard</a> · <a href='/api/report'>JSON</a> · "
                    f"<a href='/api/alerts.xml'>alerts feed</a></p></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/try":
            body = ("""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content='width=device-width,initial-scale=1'>
<title>Try the elf</title><link rel=stylesheet href=/assets/elf.css></head>
<body>__NAV__<main id=main tabindex=-1>
<h1>Try North Pole Ops Elf (read-only)</h1>
<p>These buttons call the elf's live read-only API on its Sprite. Nothing here can stop, delete, or change anything.</p>
<p><button data-url="/api/brief">Latest brief</button>
<button data-url="/api/report">Weekly savings report</button>
<button data-url="/api/costs">Daily costs</button>
<button data-url="/api/alerts.xml">Alerts feed</button>
<button data-url="/api/history">Patrol history</button>
<button data-url="/api/health">Elf health + anomalies</button>
<button data-url="/api/forecast">End-of-month forecast</button>
<button data-url="/api/policy">Savings policy (read-only)</button>
<button data-url="/api/whatif">What-if simulator</button>
<button data-url="/api/export.json">Export bundle (JSON)</button>
<button data-url="/api/budget">Budget guard</button>
<button data-url="/api/timeline">Timeline</button></p>
<p>Downloads: <a href='/api/export/journal.csv'>journal.csv</a> ·
<a href='/api/export/alerts.csv'>alerts.csv</a> ·
<a href='/api/export/costs.csv'>costs.csv</a> ·
<a href='/api/export.json'>export.json</a></p>
<pre id=out aria-live=polite aria-label='Elf API response'>Pick one. On a phone each button is full-width.</pre>
<script src=/assets/try.js defer></script><p><a href='/'>dashboard</a> · <a href='/report'>savings report</a></p></main></body>""".replace("__NAV__", NAV)).encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/api/costs":
            body, ctype = json.dumps(
                {"source": PRICE_SOURCE, "daily": cost_history()},
                indent=2).encode(), "application/json"
        elif self.route() == "/history":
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
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf history</title><link rel=stylesheet href=/assets/elf.css>"
                    f"</head><body>{NAV}<main id=main tabindex=-1>"
                    f"<h1>North Pole Ops Elf — history</h1>"
                    f"<p>Alerts feed: <a href='/api/alerts.xml'>/api/alerts.xml</a> · "
                    f"Costs JSON: <a href='/api/costs'>/api/costs</a> · "
                    f"<a href='/'>dashboard</a></p>"
                    f"<h2>Daily cost run-rate</h2><ul>{hist_rows or '<li>no journal yet</li>'}</ul>"
                    f"<h2>Reliability (gaps + failed patrols)</h2>"
                    f"<ul>{rel_rows or '<li>no gaps or failures journaled</li>'}</ul>"
                    f"<h2>Alerts</h2><ul>{alert_rows or '<li>no alerts</li>'}</ul>"
                    f"</main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/assets/elf.css":
            body, ctype = ELF_CSS.encode(), "text/css; charset=utf-8"
        elif self.route() == "/assets/try.js":
            body, ctype = TRY_JS.encode(), "text/javascript; charset=utf-8"
        elif self.route() == "/api/status":
            body, ctype = json.dumps(status_summary(record),
                                     indent=2).encode(), "application/json"
        elif self.route() == "/status":
            st = status_summary(record)
            age = st["last_patrol_age_seconds"]
            age_txt = f"{age}s ago" if age is not None else "unknown"
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf status</title>"
                    f"<link rel=stylesheet href=/assets/elf.css></head>"
                    f"<body>{NAV}<main id=main tabindex=-1>"
                    f"<h1>Elf status</h1>"
                    f"<p class=src>Source: {html.escape(str(st['source']))} · "
                    f"last patrol {html.escape(str(st['last_patrol_at']))} "
                    f"({age_txt})</p>"
                    f"<div class=statusgrid>"
                    f"<div class=stat><b>${st['run_rate_month']}/mo</b>fleet run-rate</div>"
                    f"<div class=stat><b>{st['apps']} apps · {st['machines']} machines</b>"
                    f"{st['started']} started</div>"
                    f"<div class=stat><b>{html.escape(str(st['budget_level']))}</b>budget level</div>"
                    f"<div class=stat><b>{st['anomalies']}</b>anomalies flagged</div>"
                    f"<div class=stat><b>{st['consecutive_failures']}</b>consecutive patrol failures</div>"
                    f"<div class=stat><b>{st['coverage']['coverage_pct']}%</b>"
                    f"journal coverage, {st['coverage']['patrols']} patrols, "
                    f"{st['coverage']['gaps']} gap(s)</div>"
                    f"</div><p>JSON: <a href='/api/status'>/api/status</a> · "
                    f"<a href='/'>dashboard</a></p></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/api/doctor":
            body, ctype = json.dumps(doctor_checks(record),
                                     indent=2).encode(), "application/json"
        elif self.route() == "/doctor":
            doc = doctor_checks(record)
            rows = "".join(
                f"<li><b>[{html.escape(c['status'])}]</b> "
                f"{html.escape(c['check'])} — {html.escape(c['detail'])}</li>"
                for c in doc["checks"])
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf doctor</title>"
                    f"<link rel=stylesheet href=/assets/elf.css></head>"
                    f"<body>{NAV}<main id=main tabindex=-1>"
                    f"<h1>Elf doctor — self-diagnosis</h1>"
                    f"<p>Overall <b>[{html.escape(doc['overall'])}]</b> · "
                    f"checked {html.escape(doc['checked_at'])} · "
                    f"{html.escape(doc['note'])}.</p><ul>{rows}</ul>"
                    f"<p>JSON: <a href='/api/doctor'>/api/doctor</a> · "
                    f"<a href='/verify'>journal integrity</a> · "
                    f"<a href='/status'>status</a></p></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/api/verify":
            body, ctype = json.dumps(verify_journal(),
                                     indent=2).encode(), "application/json"
        elif self.route() == "/verify":
            ver = verify_journal()
            fails = "".join(
                f"<li>line {f['line']}: {html.escape(f['problem'])}</li>"
                for f in ver["failures"])
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf journal integrity</title>"
                    f"<link rel=stylesheet href=/assets/elf.css></head>"
                    f"<body>{NAV}<main id=main tabindex=-1>"
                    f"<h1>Journal integrity — hash chain</h1>"
                    f"<p>Chain <b>{'OK' if ver['ok'] else 'BROKEN'}</b> · "
                    f"{ver['hashed']} hashed patrol(s) · "
                    f"{ver['legacy_unhashed']} legacy pre-round-14 line(s) · "
                    f"last seq {ver['last_seq']}.</p>"
                    f"<p>Head hash <code>{html.escape(str(ver['head_hash']))}</code></p>"
                    f"<p>{html.escape(ver['note'])}. Editing a hashed "
                    f"patrol after the fact breaks its hash.</p>"
                    f"<ul>{fails or '<li>no failures</li>'}</ul>"
                    f"<p>JSON: <a href='/api/verify'>/api/verify</a> · "
                    f"<a href='/doctor'>doctor</a></p></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/card.svg":
            body, ctype = share_card_svg(record), \
                "image/svg+xml; charset=utf-8"
        elif self.route() == "/api/openapi.json":
            body, ctype = json.dumps(openapi_spec(),
                                     indent=2).encode(), "application/json"
        elif self.route() == "/api":
            rows = "".join(
                f"<li><a href='{r}'><code>{r}</code></a> — "
                f"{html.escape(ROUTE_DOCS.get(r, ''))}</li>"
                for r in sorted(GET_ROUTES))
            body = (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
                    f"<meta name=viewport content='width=device-width,initial-scale=1'>"
                    f"<title>Elf API</title>"
                    f"<link rel=stylesheet href=/assets/elf.css></head>"
                    f"<body>{NAV}<main id=main tabindex=-1>"
                    f"<h1>North Pole Ops Elf API</h1>"
                    f"<p>Read-only public API, generated from the exact "
                    f"route table the elf serves. Machine-readable: "
                    f"<a href='/api/openapi.json'>OpenAPI 3.1</a>. "
                    f"Nothing here can stop, delete, or change anything.</p>"
                    f"<ul>{rows}</ul></main></body></html>").encode()
            ctype = "text/html; charset=utf-8"
        elif self.route() == "/healthz":
            body, ctype = b'{"ok": true}', "application/json"
        else:
            body, ctype = dashboard(record).encode(), "text/html; charset=utf-8"
        if not self.route() == "/healthz":
            cache_put(self.path, body, ctype)
        self.send_body(body, ctype)

    def do_POST(self):
        # Authorized action path, default OFF: needs ELF_TOKEN set in the
        # Sprite env and the same token in X-Elf-Token. Allowlist still
        # applies inside stop_machine; nothing can be deleted here.
        if self.route() in READ_ONLY_POST_ROUTES:
            self.send_error_json(
                405, "read-only for the public; simulation/export "
                "changes nothing", extra=(("Allow", "GET, HEAD"),))
            return
        if self.route() != "/api/action/stop":
            self.send_error_json(404, "no such elf route")
            return
        if not ELF_TOKEN or not hmac.compare_digest(
                self.headers.get("X-Elf-Token", ""), ELF_TOKEN):
            self.send_error_json(
                401, "action disabled or elf token required")
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n < 0 or n > MAX_POST_BYTES:
                self.send_error_json(413, "request body too large")
                return
            req = json.loads(self.rfile.read(n) or b"{}")
            result = stop_machine(discover_gateway(),
                                  str(req.get("app", "")), str(req.get("id", "")))
            make_alerts([], [{**result, "idle_seconds": 0, "saves_month": None}])
            body = json.dumps(result).encode()
            self.send_response(200)
        except Exception as exc:
            body = json.dumps({"error": exc.__class__.__name__}).encode()
            self.send_response(400)
        self.send_security_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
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
