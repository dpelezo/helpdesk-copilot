"""The console's replay files (#67) are generated, current and free of personal fields."""

import json
from pathlib import Path

from app.replay import OUT, write
from app.scenarios import SCENARIOS
from app.tracing import PERSONAL_FIELDS


def test_committed_replay_files_match_a_fresh_build(tmp_path: Path):
    fresh = {p.name: p.read_text() for p in write(tmp_path)}
    committed = {p.name: p.read_text() for p in OUT.glob("*.json")}
    assert sorted(committed) == sorted(fresh), "run: python -m app.replay"
    for name, text in fresh.items():
        assert committed[name] == text, f"{name} is stale; run: python -m app.replay"


def test_there_is_one_replay_per_scenario():
    assert sorted(p.stem for p in OUT.glob("HO-*.json")) == sorted(s.ticket for s in SCENARIOS)


def _keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from _keys(v)


def test_check_results_in_replays_carry_no_personal_fields():
    for path in OUT.glob("HO-*.json"):
        for step in json.loads(path.read_text()):
            if step.get("step") == "check":
                assert not set(_keys(step["result"])) & PERSONAL_FIELDS, path.name
        assert "@" not in path.read_text(), f"{path.name} has an email address"


def test_stale_scenario_files_are_removed(tmp_path: Path):
    (tmp_path / "HO-999.json").write_text("[]")
    write(tmp_path)
    assert not (tmp_path / "HO-999.json").exists()
