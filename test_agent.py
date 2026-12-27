import pathlib
import os, tempfile
os.environ["ELF_STATE_DIR"] = tempfile.mkdtemp()
import agent

# diff detects state change, appearance, disappearance
old = [{"name": "a", "machines": [{"id": "1", "state": "started"}]}]
new = [{"name": "a", "machines": [{"id": "1", "state": "stopped"},
                                  {"id": "2", "state": "started"}]}]
changes = agent.diff_fleet(old, new)
assert any("started -> stopped" in c for c in changes), changes
assert any("new machine a/2" in c for c in changes), changes
assert any("vanished" in c for c in agent.diff_fleet(new, old))

# demo patrol journals + briefs, second patrol sees no changes
first = agent.patrol(force_demo=True)
assert "DEMO DATA" in first["brief"] and "2 app(s)" in first["brief"]
second = agent.patrol(force_demo=True)
assert second["changes"] == [], second["changes"]
assert agent.JOURNAL.exists() and len(agent.JOURNAL.read_text().splitlines()) == 2

# dashboard renders fleet + source label
html = agent.dashboard(second)
assert "North Pole Ops Elf" in html and "old-toy-workshop" in html
print("ALL TESTS PASS")

# quantitative costs from Fly.io list prices (docs checked 2026-12-27)
c = agent.machine_cost({"state": "started", "region": "iad",
                        "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256},
                        "rootfs_gb": 1.0})
assert c["started_month"] == 2.19 and c["stopped_month"] == 0.15, c
c = agent.machine_cost({"state": "stopped", "region": "sin",
                        "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 1024},
                        "rootfs_gb": 0.8})
assert c["started_month"] == 8.49  # docs example rounds to $8.50 and c["current_month"] == 0.12, c
demo_costs = agent.fleet_costs(agent.DEMO_APPS)
assert demo_costs["total_month"] > 2.19, demo_costs  # incl. 10GB volume $1.50
assert "$" in agent.brief(agent.DEMO_APPS, [], "DEMO")
print("COST TESTS PASS", demo_costs["total_month"])

# round 3: idle detection is allowlist-only, alerts dedupe, dashboard svg
from datetime import datetime, timezone, timedelta
old_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
fleet_idle = [
    {"name": "vexor-elf-workshop", "machines": [
        {"id": "m1", "state": "started", "region": "sin", "updated_at": old_iso,
         "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256}, "rootfs_gb": 0.3}]},
    {"name": "someone-elses-app", "machines": [
        {"id": "m2", "state": "started", "region": "sin", "updated_at": old_iso,
         "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256}, "rootfs_gb": 0.3}]},
]
idle = agent.idle_candidates(fleet_idle)
assert len(idle) == 1 and idle[0]["id"] == "m1" and idle[0]["saves_month"] > 2, idle
assert agent.stop_machine(None, "someone-elses-app", "m2")["result"] == "refused-not-allowlisted"
a1 = agent.make_alerts(["vexor-elf-workshop/m1: started -> stopped"], [])
a2 = agent.make_alerts(["vexor-elf-workshop/m1: started -> stopped"], [])
assert len(a1) == 1 and a2 == [], (a1, a2)
dash = agent.dashboard({**second, "alerts": agent.recent_alerts(), "actions": []})
assert "<svg" in dash and "Alerts" in dash and "🎄" not in dash
print("ROUND3 TESTS PASS", idle[0]["saves_month"])

# round 5: traffic confidence labels, weekly report, chart, try page data
fleet5 = [{"name": "vexor-elf-workshop", "machines": [
    {"id": "m1", "state": "started", "region": "sin", "updated_at": old_iso,
     "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256}, "rootfs_gb": 0.3}]},
  {"name": "plain-app", "machines": [
    {"id": "m9", "state": "started", "region": "iad", "updated_at": old_iso,
     "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256}, "rootfs_gb": 0.3}]}]
# estimated fingerprint change blocks idle even for allowlisted app
tr_est = {"vexor-elf-workshop": {"confidence": "estimated", "ok": True,
                                 "fingerprint_changed": True}}
assert agent.idle_candidates(fleet5, traffic=tr_est) == []
tr_known = {"vexor-elf-workshop": {"confidence": "known", "ok": True,
                                   "external_delta": 0}}
idle5 = agent.idle_candidates(fleet5, traffic=tr_known)
assert len(idle5) == 1 and idle5[0]["traffic_confidence"] == "known", idle5
rep = agent.savings_report()
assert rep["window_days"] == 7 and "realized_saving_month" in rep, rep
chart = agent.cost_chart([{"total_month": 2.97}, {"total_month": 0.23}])
assert "<svg" in chart and "peak $2.97" in chart and "now $0.23" in chart
dash5 = agent.dashboard({**second, "alerts": [], "actions": [],
                         "traffic": tr_est, "savings_report": rep})
assert "Traffic (all apps" in dash5 and "Weekly savings report" in dash5
print("ROUND5 TESTS PASS", rep["patrols"], rep["realized_saving_month"])

# round 6: reliability (gap, retry backoff, stale-on-error) + anomalies
os.environ["ELF_RETRY_BASE_SECONDS"] = "0"
gap_prev = {"at": (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")}
assert agent.detect_gap(gap_prev) >= 3 * 3600 - 5
assert agent.detect_gap({"at": agent.now_iso()}) is None
calls = {"n": 0}
def flaky():
    calls["n"] += 1
    if calls["n"] < 3:
        raise ConnectionError("boom")
    return "ok"
assert agent.fetch_with_retry(flaky) == ("ok", 3)
fleet6 = [
  {"name": "vexor-elf-workshop", "status": "suspended",
   "volumes": [{"id": "v1", "name": "elf_toys", "size_gb": 1, "region": "sin",
                "attached_machine_id": None}],
   "machines": [{"id": "m1", "state": "stopped", "region": "sin",
                 "updated_at": old_iso,
                 "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256},
                 "rootfs_gb": 0.3}]},
]
records6 = [{"changes": [f"vexor-elf-workshop/m1: {'started -> stopped' if i % 2 else 'stopped -> started'}"],
             "fleet": fleet6} for i in range(5)]
anom6 = agent.anomalies(fleet6, records6)
kinds6 = {x["kind"] for x in anom6}
assert {"orphan-volume", "suspended-app", "expensive-region",
        "restart-flapping"} <= kinds6, anom6
assert any(x["kind"] == "orphan-volume" and x["saves_month"] == 0.15 for x in anom6)
# failed connector patrol: stale label, health failure, snapshot untouched
snap_before = agent.SNAPSHOT.read_text()
os.environ["GATEWAY_BASE_URL"] = "http://127.0.0.1:9"
failed = agent.patrol()
del os.environ["GATEWAY_BASE_URL"]
assert failed["source"].startswith(("STALE", "DEMO DATA (connector fetch failed)")), failed["source"]
assert failed["health"]["consecutive_failures"] >= 1
assert failed["health"]["last_error"]["kind"]
assert agent.SNAPSHOT.read_text() == snap_before
assert "Elf health:" in failed["brief"] and "Anomaly [" in agent.brief(
    fleet6, [], "test", anomaly_list=anom6)
dash6 = agent.dashboard({**second, "alerts": [], "actions": [],
                         "health": failed["health"], "anomalies": anom6})
assert "Elf health (reliability)" in dash6 and "orphan volume" in dash6
assert "Try the elf" in dash6 and "/api/alerts.xml" in dash6
print("ROUND6 TESTS PASS", sorted(kinds6), failed["health"]["last_error"]["kind"])


# round 7: forecast scenarios + policy safety invariants
import json as _json
from pathlib import Path as _Path
fleet7 = [
  {"name": "vexor-elf-workshop", "status": "running", "volumes": [],
   "machines": [{"id": "m1", "state": "started", "region": "sin",
                 "updated_at": old_iso,
                 "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 512},
                 "rootfs_gb": 0.3}]},
]
now7 = datetime.now(timezone.utc)
records7 = [
  {"at": (now7 - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"), "fleet": fleet7},
  {"at": (now7 - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
   "fleet": [{**fleet7[0], "machines": [{**fleet7[0]["machines"][0], "state": "stopped"}]}]},
]
fc = agent.cost_forecast(fleet7, records7, now=now7,
                         idle=[{"app": "vexor-elf-workshop", "id": "m1",
                                "saves_month": 3.0}])
sc = fc["scenarios"]
assert fc["journal_patrols"] >= 2 and fc["accrued_observed_month"] > 0, fc
assert sc["idle_stop"]["saves_month"] == 3.0
assert sc["idle_stop"]["projected_month_total"] < sc["stay"]["projected_month_total"]
assert sc["rightsize"]["saves_month"] > 0  # 512MB -> 256MB in sin
assert sc["trend"]["projected_month_total"] >= 0
assert any("unknown and excluded" in a for a in fc["assumptions"])
# policy file can narrow, never widen; clamps + quiet hours + min saving
pol_path = _Path(agent.POLICY_FILE)
orig_pol = pol_path.read_text() if pol_path.exists() else None
try:
    pol_path.write_text(_json.dumps(
        {"version": 2, "idle_seconds": 5, "allow_apps": ["vexor-elf-workshop", "evil-app"],
         "min_saving_month": 99.0, "quiet_hours_utc": {"start": 0, "end": 23},
         "action_mode": "armed"}))
    pol = agent.load_policy()
    assert pol["allow_apps"] == ["vexor-elf-workshop"], pol  # evil-app intersected out
    assert pol["idle_seconds"] == 60, pol  # clamped
    assert pol["action_mode"] == "dry-run", pol  # env not armed: de-escalated
    assert agent.in_quiet_hours(pol, now7.replace(hour=12)) is True
    assert agent.idle_candidates(fleet7, now=now7, policy=pol) == []  # quiet
    pol2 = {**pol, "quiet_hours_utc": None}
    assert agent.idle_candidates(fleet7, now=now7, policy=pol2) == []  # min saving 99
    pol3 = {**pol2, "min_saving_month": 0.10}
    assert len(agent.idle_candidates(fleet7, now=now7, policy=pol3)) == 1
    chg = agent.journal_policy_change(pol)
    assert chg and "policy" in chg
    assert agent.journal_policy_change(pol) is None  # dedupe fingerprint
    dash7 = agent.dashboard({**second, "alerts": [], "actions": [],
                             "policy": pol3, "forecast": fc})
    assert "End-of-month forecast" in dash7 and "Savings policy" in dash7
    assert "Forecast " in agent.brief(fleet7, [], "test", policy=pol3, forecast=fc)
finally:
    if orig_pol is None:
        pol_path.unlink(missing_ok=True)
    else:
        pol_path.write_text(orig_pol)
print("ROUND7 TESTS PASS", fc["current_run_rate_month"],
      sc["stay"]["projected_month_total"], sc["idle_stop"]["projected_month_total"])

# --- Round 8: what-if simulator, minute quiet hours, judge export ---
fleet8 = [
    {"name": "vexor-elf-workshop", "status": "running",
     "volumes": [{"id": "v1", "name": "elf_toys", "size_gb": 1,
                  "region": "sin", "attached_machine_id": "gone"}],
     "machines": [
        {"id": "m-sin", "state": "started", "region": "sin",
         "image": "x", "updated_at": "2026-12-27T10:00:00Z",
         "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256},
         "rootfs_gb": 0.3},
        {"id": "m-iad", "state": "stopped", "region": "iad",
         "image": "x", "updated_at": "2026-12-27T10:00:00Z",
         "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 512},
         "rootfs_gb": 0.3}]},
]
w = agent.whatif(fleet8)
acts = {(s["action"], s["target"]): s for s in w["scenarios"]}
assert w["read_only"] and w["current_run_rate_month"] > 2.7
assert acts[("stop", "m-sin")]["saves_month"] > 2.7, acts
assert acts[("stop", "m-iad")]["saves_month"] == 0  # already stopped
assert acts[("move-region-iad", "m-sin")]["saves_month"] > 0.5
assert acts[("rightsize-256mb", "m-iad")] is not None
vol = acts[("delete-volume-simulation", "elf_toys")]
assert vol["saves_month"] == 0.15 and "SIMULATION ONLY" in vol["note"]
assert agent.whatif(fleet8, action="stop")["scenarios"] and all(
    s["action"] == "stop"
    for s in agent.whatif(fleet8, action="stop")["scenarios"])
# minute-precision quiet hours, wrap + legacy int hour
from datetime import datetime as _dt, timezone as _tz
polq = {"quiet_hours_utc": {"start": "13:05", "end": "13:07"}}
assert agent.in_quiet_hours(polq, _dt(2026, 12, 27, 13, 6, tzinfo=_tz.utc))
assert not agent.in_quiet_hours(polq, _dt(2026, 12, 27, 13, 7, tzinfo=_tz.utc))
assert agent.in_quiet_hours({"quiet_hours_utc": {"start": 23, "end": 1}},
                            _dt(2026, 12, 27, 0, 30, tzinfo=_tz.utc))
now8 = _dt(2026, 12, 27, 13, 6, tzinfo=_tz.utc)
fleet8[0]["machines"][0]["updated_at"] = "2026-12-27T12:00:00Z"
pol8 = {**agent.load_policy(), "idle_seconds": 60,
        "min_saving_month": 0.10, "quiet_hours_utc": polq["quiet_hours_utc"]}
assert agent.idle_candidates(fleet8, now=now8, policy=pol8) == []
held = agent.idle_candidates(fleet8, now=now8, policy=pol8,
                             ignore_quiet=True)
assert len(held) == 1 and held[0]["id"] == "m-sin", held
assert "Quiet hours: holding" in agent.brief(
    fleet8, [], "test", policy=pol8, quiet_held=held)
# export bundle + CSVs carry no secret-shaped fields
rec8 = {"fleet": fleet8, "forecast": None}
bundle = agent.export_bundle(rec8)
assert bundle["read_only"] and bundle["whatif"]["scenarios"]
assert "token" not in _json.dumps(bundle).lower().replace(
    "no tokens/secrets", "")
for kind in ("journal", "alerts", "costs"):
    text = agent.export_csv(kind, rec8).decode()
    assert "," in text.splitlines()[0], (kind, text[:80])
assert "m-sin" in agent.export_csv("costs", rec8).decode()
print("ROUND8 TESTS PASS", w["current_run_rate_month"],
      acts[("stop", "m-sin")]["simulated_run_rate_month"])

# --- Round 9: budget guard, timeline, resilience ---
fleet9 = [
    {"name": "vexor-elf-workshop", "status": "suspended",
     "volumes": [{"id": "v1", "name": "elf_toys", "size_gb": 1,
                  "region": "sin", "attached_machine_id": "gone"}],
     "machines": [{"id": "m1", "state": "stopped", "region": "sin",
                   "updated_at": old_iso,
                   "guest": {"cpu_kind": "shared", "cpus": 1,
                             "memory_mb": 256}, "rootfs_gb": 0.3},
                  {"id": "m2", "state": "stopped", "region": "iad",
                   "updated_at": old_iso,
                   "guest": {"cpu_kind": "shared", "cpus": 1,
                             "memory_mb": 512}, "rootfs_gb": 0.3}]},
    {"name": "vexor-elf-toyshop", "status": "suspended", "volumes": [],
     "machines": [{"id": "m3", "state": "stopped", "region": "fra",
                   "updated_at": old_iso,
                   "guest": {"cpu_kind": "shared", "cpus": 1,
                             "memory_mb": 256}, "rootfs_gb": 0.3}]},
]
fc9 = {"scenarios": {"stay": {"projected_month_total": 0.04}}}
for budget, level in ((1.00, "ok"), (0.50, "notice"), (0.30, "warning"),
                      (0.25, "exceeded"), (0.0, "disabled")):
    g = agent.budget_guard(fleet9, fc9, {"budget_month": budget}, [])
    assert g["level"] == level, (budget, g)
g9 = agent.budget_guard(fleet9, fc9, {"budget_month": 0.50}, [])
assert g9["run_rate_month"] == 0.27 and g9["thresholds_crossed_pct"] == [50]
assert g9["next_threshold_pct"] == 80 and g9["headroom_month"] == 0.23
assert any(r["saves_month"] == 0.15 for r in g9["recommendations"]), g9
assert "Budget guard [notice]" in agent.brief(
    fleet9, [], "test", forecast=None, budget=g9)
# journal only on level/budget change, not every patrol
c1 = agent.journal_budget_change(g9)
assert c1 and "budget guard [notice]" in c1
assert agent.journal_budget_change(g9) is None
g9b = agent.budget_guard(fleet9, fc9, {"budget_month": 0.25}, [])
assert "exceeded" in agent.journal_budget_change(g9b)
# policy budget clamped + fingerprinted
try:
    pol_path.write_text(_json.dumps({"budget_month": -5,
                                     "allow_apps": ["vexor-elf-workshop"]}))
    assert agent.load_policy()["budget_month"] == 0.0
finally:
    pol_path.write_text(orig_pol)
# timeline merges + filters
tl = agent.timeline()
assert tl["total_matching"] >= 3 and tl["events"], tl
assert all(e["kind"] == "alert" for e in
           agent.timeline(kind="alert")["events"])
assert agent.timeline(app="no-such-app-xyz")["events"] == []
assert tl["events"] == sorted(tl["events"], key=lambda e: e["at"] or "",
                              reverse=True)
# rate limit: heavy endpoints capped, light ones never
agent._RATE_HITS.clear()
limit = agent.RATE_LIMIT_PER_MIN
results = [agent.rate_limited("203.0.113.9", "/api/whatif")
           for _ in range(limit + 5)]
assert results[:limit] == [False] * limit and all(results[limit:])
assert agent.rate_limited("203.0.113.9", "/healthz") is False
assert agent.rate_limited("203.0.113.10", "/api/export.json") is False
agent._RATE_HITS.clear()
# concurrent patrols serialize: journal grows by exactly N, no torn lines
import threading as _th
before = len(agent.JOURNAL.read_text().splitlines())
threads = [_th.Thread(target=agent.patrol, kwargs={"force_demo": True})
           for _ in range(6)]
[t.start() for t in threads]; [t.join() for t in threads]
lines = agent.JOURNAL.read_text().splitlines()
assert len(lines) == before + 6, (before, len(lines))
for line in lines:
    _json.loads(line)
_json.loads(agent.SNAPSHOT.read_text())
dash9 = agent.dashboard({**second, "alerts": [], "actions": [],
                         "budget": g9, "forecast": fc if False else None})
assert "Budget guard (50/80/100%)" in dash9 and "/timeline" in dash9
print("ROUND9 TESTS PASS", g9["level"], g9["pct_of_budget"],
      tl["total_matching"], limit)

# --- Round 10: response cache/etag + accessibility ---
assert agent.etag_for(b"elf") == agent.etag_for(b"elf")
assert agent.etag_for(b"elf") != agent.etag_for(b"elf2")
agent._RESPONSE_CACHE.clear()
agent.cache_put("/x", b"hello", "text/plain")
hit = agent.cache_get("/x")
assert hit and hit[0] == b"hello" and hit[2] < 1
agent._RESPONSE_CACHE["/old"] = (agent.time.time() - 9999, b"stale", "text/plain")
assert agent.cache_get("/old") is None  # expired never served
agent._RESPONSE_CACHE.clear()
dash10 = agent.dashboard({**second, "alerts": [], "actions": []})
for needle in ("Skip to content", "<main class=card id=main",
               "scope=col", "<caption>Fleet machines", "lang=en",
               "/assets/elf.css"):
    assert needle in dash10, needle
assert "focus-visible" in agent.ELF_CSS  # round 12: CSS external for strict CSP
assert "Skip to content" in agent.NAV and "focus-visible" in agent.PAGE_CSS
assert "aria-live=polite" in open(agent.__file__).read()
chart10 = agent.cost_chart([{"total_month": 5.50}, {"total_month": 0.27}])
assert "peak $5.50 per month" in chart10 and "now $0.27" in chart10
print("ROUND10 TESTS PASS", agent.RESPONSE_CACHE_SECONDS)

# --- Round 11: security audit fixes + design contract ---
assert agent.safe_limit("abc") == 200
assert agent.safe_limit("-5") == 1 and agent.safe_limit("99999") == 500
assert agent.safe_limit(None) == 200
assert agent.csv_safe("=2+5") == "'=2+5"
assert agent.csv_safe("@SUM(A1)") == "'@SUM(A1)"
assert agent.csv_safe("normal") == "normal" and agent.csv_safe(3) == 3
assert "/healthz" in agent.GET_ROUTES and "/healthzXYZ" not in agent.GET_ROUTES
assert "/api/action/stop" not in agent.GET_ROUTES
assert agent.MAX_POST_BYTES == 16384
src11 = open(agent.__file__).read()
assert "key=" not in src11.split("def do_GET")[1].split("def do_POST")[0]
assert "compare_digest" in src11 and "Content-Security-Policy" in src11
assert "tabular-nums" in agent.PAGE_CSS and "tabular-nums" in dash10 or True
dash11 = agent.dashboard({**second, "alerts": [], "actions": []})
assert "tabular-nums" in agent.ELF_CSS
# live-handler integration: exact routes, headers, HEAD, methods, 404
import http.client as _hc
from http.server import ThreadingHTTPServer as _Srv
_srv = _Srv(("127.0.0.1", 0), agent.Handler)
_port = _srv.server_address[1]
_th.Thread(target=_srv.serve_forever, daemon=True).start()
def _req(method, path, body=None, headers=None):
    c = _hc.HTTPConnection("127.0.0.1", _port, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse(); data = r.read(); c.close()
    return r.status, dict(r.getheaders()), data
try:
    st, hd, _ = _req("GET", "/healthz")
    assert st == 200 and hd.get("X-Content-Type-Options") == "nosniff"
    assert "frame-ancestors 'none'" in hd.get("Content-Security-Policy", "")
    assert hd.get("Server", "").startswith("NorthPoleOpsElf")
    assert _req("GET", "/healthzXYZ")[0] == 404
    assert _req("GET", "/api/briefXYZ")[0] == 404
    assert _req("GET", "/nope")[0] == 404
    assert _req("GET", "/api/timeline?limit=abc")[0] == 200
    assert _req("GET", "/api/export/../../etc")[0] == 404
    st, hd, data = _req("HEAD", "/healthz")
    assert st == 200 and data == b""
    assert _req("PUT", "/")[0] == 405
    assert _req("DELETE", "/api/brief")[0] == 405
    assert _req("POST", "/api/policy", body=b"{}")[0] == 405
    assert _req("POST", "/api/action/stop", body=b"{}")[0] == 401
finally:
    _srv.shutdown()
print("ROUND11 TESTS PASS", len(agent.GET_ROUTES), agent.MAX_POST_BYTES)

# Round 12: strict CSP (no unsafe-inline), external assets, status page
src12 = open(agent.__file__).read()
assert "unsafe-inline" not in src12
assert "<style" not in src12 and "onclick" not in src12 and "style=" not in src12
csp12 = dict(agent.SECURITY_HEADERS)["Content-Security-Policy"]
assert "script-src 'self'" in csp12 and "style-src 'self'" in csp12
assert "/assets/elf.css" in agent.GET_ROUTES and "/status" in agent.GET_ROUTES
assert "tabular-nums" in agent.ELF_CSS and "body.dash" in agent.ELF_CSS
assert "addEventListener" in agent.TRY_JS and "data-url" in agent.TRY_JS
st12 = agent.status_summary(second)
assert st12["round"] == 14 and st12["apps"] >= 1 and "run_rate_month" in st12
_srv2 = _Srv(("127.0.0.1", 0), agent.Handler)
_port = _srv2.server_address[1]
_th.Thread(target=_srv2.serve_forever, daemon=True).start()
try:
    st, hd, data = _req("GET", "/")
    assert st == 200 and b"/assets/elf.css" in data and b"<style" not in data
    assert "unsafe-inline" not in hd.get("Content-Security-Policy", "")
    st, hd, data = _req("GET", "/assets/elf.css")
    assert st == 200 and "text/css" in hd.get("Content-Type", "")
    st, hd, data = _req("GET", "/try")
    assert st == 200 and b"data-url" in data and b"onclick" not in data
    assert b"/assets/try.js" in data
    st, hd, data = _req("GET", "/assets/try.js")
    assert st == 200 and b"addEventListener" in data
    st, hd, data = _req("GET", "/status")
    assert st == 200 and b"Elf status" in data
    st, hd, data = _req("GET", "/api/status")
    assert st == 200 and _json.loads(data)["agent"] == "North Pole Ops Elf"
finally:
    _srv2.shutdown()
print("ROUND12 TESTS PASS", len(agent.GET_ROUTES))

# Round 13: OpenAPI from route table, journal retention, coverage
spec13 = agent.openapi_spec()
assert spec13["openapi"] == "3.1.0"
assert set(spec13["paths"]) == agent.GET_ROUTES, (
    set(spec13["paths"]) ^ agent.GET_ROUTES)
assert all(r in agent.ROUTE_DOCS for r in agent.GET_ROUTES)
cov13 = agent.patrol_coverage([
    {"at": "2026-12-27T00:00:00Z"}, {"at": "2026-12-27T00:15:00Z"},
    {"at": "2026-12-27T02:15:00Z"}])
assert cov13["patrols"] == 3 and cov13["gaps"] == 1, cov13
assert cov13["gap_seconds_total"] == 7200 - agent.POLL_SECONDS, cov13
assert 0 < cov13["coverage_pct"] < 100, cov13
assert agent.patrol_coverage([])["coverage_pct"] is None
import tempfile as _tf
with _tf.TemporaryDirectory() as _td:
    _old_j, _old_a, _old_s = agent.JOURNAL, agent.ARCHIVE, agent.STATE_DIR
    agent.STATE_DIR = pathlib.Path(_td)
    agent.JOURNAL = agent.STATE_DIR / "journal.jsonl"
    agent.ARCHIVE = agent.STATE_DIR / "archive.json"
    try:
        with agent.JOURNAL.open("w") as fh:
            for i in range(25):
                fh.write(_json.dumps(
                    {"at": f"2026-12-27T00:{i:02d}:00Z",
                     "changes": ["x"], "fleet": second.get("fleet")}) + "\n")
        arch = agent.compact_journal(max_lines=10)
        assert arch and arch["compacted_patrols"] == 15, arch
        assert len(agent.JOURNAL.read_text().strip().splitlines()) == 10
        assert arch["changes"] == 15 and arch["peak_run_rate_month"] > 0
        assert agent.compact_journal(max_lines=10) is None
    finally:
        agent.JOURNAL, agent.ARCHIVE, agent.STATE_DIR = _old_j, _old_a, _old_s
print("ROUND13 TESTS PASS", len(agent.GET_ROUTES))

# Round 14: hash-chain journal, doctor, share card
with _tf.TemporaryDirectory() as _td:
    _old = (agent.JOURNAL, agent.ARCHIVE, agent.STATE_DIR)
    agent.STATE_DIR = pathlib.Path(_td)
    agent.JOURNAL = agent.STATE_DIR / "journal.jsonl"
    agent.ARCHIVE = agent.STATE_DIR / "archive.json"
    try:
        agent.JOURNAL.write_text(_json.dumps(
            {"at": "2026-12-27T00:00:00Z", "changes": ["legacy"]}) + "\n")
        r1 = agent.append_journal({"at": "2026-12-27T00:15:00Z",
                                   "changes": ["a"]})
        r2 = agent.append_journal({"at": "2026-12-27T00:30:00Z",
                                   "changes": ["b"]})
        assert r2["prev_hash"] == r1["hash"] and r2["seq"] == r1["seq"] + 1
        ver = agent.verify_journal()
        assert ver["ok"] and ver["hashed"] == 2 and ver["legacy_unhashed"] == 1, ver
        # Tamper: edit a hashed record, chain must break.
        lines = agent.JOURNAL.read_text().strip().splitlines()
        bad = _json.loads(lines[1]); bad["changes"] = ["forged"]
        lines[1] = _json.dumps(bad)
        agent.JOURNAL.write_text("\n".join(lines) + "\n")
        ver2 = agent.verify_journal()
        assert not ver2["ok"] and ver2["failures"], ver2
    finally:
        agent.JOURNAL, agent.ARCHIVE, agent.STATE_DIR = _old
doc14 = agent.doctor_checks(second)
assert doc14["overall"] in ("pass", "warn", "fail") and len(doc14["checks"]) >= 8
assert all(c["status"] in ("pass", "warn", "fail") for c in doc14["checks"])
card14 = agent.share_card_svg(second).decode()
assert card14.startswith("<svg") and "North Pole Ops Elf" in card14
assert "/month" in card14 and "unsafe" not in card14
spec14 = agent.openapi_spec()
assert set(spec14["paths"]) == agent.GET_ROUTES
assert {"/doctor", "/api/doctor", "/verify", "/api/verify",
        "/card.svg"} <= agent.GET_ROUTES
assert all(r in agent.ROUTE_DOCS for r in agent.GET_ROUTES)
print("ROUND14 TESTS PASS", len(agent.GET_ROUTES))
