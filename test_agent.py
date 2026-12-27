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
