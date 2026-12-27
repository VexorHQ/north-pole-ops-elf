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
