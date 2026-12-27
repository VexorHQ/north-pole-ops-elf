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
