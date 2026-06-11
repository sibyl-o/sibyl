"""load_nightly_regime_state — the seam that hands the nightly regime to the
live executor (RegimeExecutionTactics.adjust_from_state)."""

from __future__ import annotations

import json

from sibyl.learning.regime_state import load_nightly_regime_state


def test_missing_snapshot_returns_none(tmp_path):
    assert load_nightly_regime_state(tmp_path) is None


def test_loads_persisted_fields_and_ignores_unknown(tmp_path):
    d = tmp_path / "regime"
    d.mkdir()
    (d / "state.json").write_text(
        json.dumps(
            {
                "hmm_regime": 0,  # bear
                "macro_regime": 3,  # crisis
                "credit_regime": 2,  # risk-off
                "_updated_at": "2026-06-11T00:00:00Z",  # unknown key → ignored
            }
        )
    )
    state = load_nightly_regime_state(tmp_path)
    assert state is not None
    assert state.hmm_regime == 0
    assert state.macro_regime == 3
    assert state.credit_regime == 2


def test_corrupt_snapshot_returns_none(tmp_path):
    d = tmp_path / "regime"
    d.mkdir()
    (d / "state.json").write_text("{not valid json")
    assert load_nightly_regime_state(tmp_path) is None
