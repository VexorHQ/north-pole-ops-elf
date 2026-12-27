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
