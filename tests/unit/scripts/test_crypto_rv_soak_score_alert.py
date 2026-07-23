"""Tests for scripts/crypto_rv_soak_score_alert.py::decide_alert (the pure
threshold/verdict-latch decision) + _load_state coercion. scripts/ is not on
sys.path, so load by path.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_mod = _load("crypto_rv_soak_score_alert")
decide_alert = _mod.decide_alert

_FRESH: dict = {"verdict": None, "n": 0, "milestones": [], "last_decision": None}


class TestDecideAlert:
    def test_early_soak_is_silent(self):
        should, state, reason = decide_alert(_FRESH, n=0, verdict="CONTINUE")
        assert should is False and reason == ""
        assert state == {"verdict": "CONTINUE", "n": 0, "milestones": [], "last_decision": None}

    def test_growing_but_pre_milestone_is_silent(self):
        should, _, reason = decide_alert(_FRESH, n=50, verdict="CONTINUE")
        assert should is False and reason == ""

    def test_first_milestone_100_alerts(self):
        should, state, reason = decide_alert(_FRESH, n=100, verdict="CONTINUE")
        assert should is True
        assert "n>=100" in reason
        assert state["milestones"] == [100]

    def test_milestone_not_realerted(self):
        prev = {"verdict": "CONTINUE", "n": 100, "milestones": [100], "last_decision": None}
        should, _, reason = decide_alert(prev, n=130, verdict="CONTINUE")
        assert should is False and reason == ""

    def test_verdict_flip_to_stop_alerts(self):
        prev = {"verdict": "CONTINUE", "n": 100, "milestones": [100], "last_decision": None}
        should, state, reason = decide_alert(prev, n=110, verdict="STOP")
        assert should is True
        assert "verdict -> STOP" in reason
        assert state["last_decision"] == "STOP"

    def test_stop_stays_stop_no_respam(self):
        prev = {"verdict": "STOP", "n": 110, "milestones": [100], "last_decision": "STOP"}
        should, _, reason = decide_alert(prev, n=180, verdict="STOP")
        assert should is False and reason == ""

    def test_stop_continue_stop_oscillation_is_silent(self):
        # THE key spam case: a boundary metric flapping STOP<->CONTINUE must not
        # re-fire STOP. The latch keys on last_decision (STOP), which CONTINUE
        # does not reset.
        after_stop = {"verdict": "STOP", "n": 110, "milestones": [100], "last_decision": "STOP"}
        # dip back to CONTINUE -> silent, last_decision stays STOP
        should1, mid, r1 = decide_alert(after_stop, n=112, verdict="CONTINUE")
        assert should1 is False and r1 == ""
        assert mid["last_decision"] == "STOP"
        # back to STOP -> STILL silent (same decision as last alerted)
        should2, _, r2 = decide_alert(mid, n=115, verdict="STOP")
        assert should2 is False and r2 == ""

    def test_stop_to_go_genuine_flip_alerts(self):
        prev = {"verdict": "STOP", "n": 500, "milestones": [100, 440], "last_decision": "STOP"}
        should, state, reason = decide_alert(prev, n=520, verdict="GO")
        assert should is True
        assert "verdict -> GO" in reason
        assert state["last_decision"] == "GO"

    def test_go_band_entry_crosses_two_milestones_and_flips(self):
        should, state, reason = decide_alert(_FRESH, n=440, verdict="GO")
        assert should is True
        assert "n>=100,440" in reason and "verdict -> GO" in reason
        assert state["milestones"] == [100, 440]
        assert state["last_decision"] == "GO"

    def test_continue_can_still_alert_on_milestone(self):
        prev = {"verdict": "CONTINUE", "n": 200, "milestones": [100], "last_decision": None}
        should, state, reason = decide_alert(prev, n=440, verdict="CONTINUE")
        assert should is True
        assert reason == "crossed n>=440"
        assert state["milestones"] == [100, 440]


class TestLoadState:
    def test_missing_file_is_fresh(self, tmp_path: Path):
        state = _mod._load_state(tmp_path / "nope.json")
        assert state["milestones"] == [] and state["verdict"] is None

    def test_corrupt_json_is_fresh(self, tmp_path: Path):
        p = tmp_path / "state.json"
        p.write_text("{not json")
        assert _mod._load_state(p)["milestones"] == []

    def test_wrong_typed_milestones_coerced_to_list(self, tmp_path: Path):
        # a wrong-typed milestones field must not later crash decide_alert's set()
        p = tmp_path / "state.json"
        p.write_text(json.dumps({"verdict": "STOP", "milestones": 5, "last_decision": "STOP"}))
        state = _mod._load_state(p)
        assert state["milestones"] == []
        # The point: decide_alert does NOT raise on the bad field. Coercion
        # dropped the milestones history, so n=120 re-crosses 100 (one acceptable
        # re-ping); last_decision=STOP is preserved so no duplicate verdict alert.
        should, _, reason = decide_alert(state, n=120, verdict="STOP")
        assert should is True and reason == "crossed n>=100"
