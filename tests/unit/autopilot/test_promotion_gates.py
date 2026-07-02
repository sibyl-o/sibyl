"""Tests for the two-stage-gate panel assembler (``promotion_gates``).

``promotion_trial_registry`` (migration 044) stores NO status/verdict column —
the verdict is computed on read via ``live_confirmation``. These tests pin:

* one row per pre-registered trial, with the FROZEN thresholds + incumbent +
  registered_at passed through verbatim;
* per-trial verdict isolation — one broken ``live_confirmation`` degrades THAT
  row's ``live`` block to ``{"error": ...}`` without blanking the list;
* whole-payload fail-soft — a broken registry read returns
  ``{trials: [], error}``, never raises.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sibyl.autopilot import promotion_candidates as pc_mod
from sibyl.autopilot.live_confirmation import (
    PASS_NON_INFERIORITY,
    LiveConfirmation,
)
from sibyl.autopilot.promotion_candidates import build_gate_trials, promotion_gates

_NOW = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)


def _trial_row(
    *,
    trial_id: int,
    model_id: str,
    model_version: int = 8,
    domain: str = "equities",
) -> dict[str, Any]:
    return {
        "trial_id": trial_id,
        "model_id": model_id,
        "model_version": model_version,
        "domain": domain,
        "metric_kind": "composite_rank_ic",
        "min_n": 12,
        "superiority_n": 26,
        "epsilon_degradation": 0.01,
        "margin": 0.005,
        "max_mismatch_frac": 0.5,
        "incumbent_id": "equities_v7",
        "incumbent_version": 7,
        "registered_at": _NOW,
    }


def _lc(model_id: str, version: int, domain: str) -> LiveConfirmation:
    return LiveConfirmation(
        domain=domain,
        challenger_id=model_id,
        challenger_version=version,
        incumbent_id="equities_v7",
        incumbent_version=7,
        metric_kind="composite_rank_ic",
        verdict=PASS_NON_INFERIORITY,
        stage="non_inferiority",
        passed=True,
        pre_registered=True,
        n_matched=15,
        n_dropped_universe_mismatch=1,
        mismatch_frac=0.0625,
        mean_delta=0.011,
        delta_ci_low=0.002,
        delta_ci_high=0.02,
        low_sample=False,
        min_n=12,
        superiority_n=26,
        reason="PASS (non-inferiority)",
    )


class _GateDb:
    """Serves canned trial rows for the two-stage-gate select."""

    def __init__(self, rows: list[dict[str, Any]], *, raise_on_select: bool = False):
        self._rows = rows
        self._raise = raise_on_select

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        if self._raise:
            raise RuntimeError("PG down")
        if "FROM promotion_trial_registry" in query:
            return list(self._rows)
        return []

    def fetch_one_dict(self, query: str, params: Any = None) -> dict[str, Any] | None:
        return None

    def execute_returning(self, query: str, params: Any = None) -> tuple[Any, ...] | None:
        return None


def test_one_row_per_trial_with_frozen_thresholds(monkeypatch) -> None:
    db = _GateDb([_trial_row(trial_id=1, model_id="equities_v8")])
    monkeypatch.setattr(
        pc_mod,
        "live_confirmation",
        lambda db, *, domain, challenger_id, challenger_version, config=None: _lc(
            challenger_id, challenger_version, domain
        ),
    )
    trials = build_gate_trials(db)
    assert len(trials) == 1
    t = trials[0]
    assert t["trial_id"] == 1
    assert t["model_id"] == "equities_v8"
    assert t["model_version"] == 8
    assert t["domain"] == "equities"
    assert t["incumbent_id"] == "equities_v7"
    assert t["incumbent_version"] == 7
    assert t["registered_at"] is not None
    # FROZEN thresholds pass through verbatim.
    assert t["frozen_thresholds"] == {
        "min_n": 12,
        "superiority_n": 26,
        "epsilon_degradation": 0.01,
        "margin": 0.005,
        "max_mismatch_frac": 0.5,
    }
    # Live verdict block: {decision, n_matched, delta, ci, ...}.
    live = t["live"]
    assert live["decision"] == PASS_NON_INFERIORITY
    assert live["passed"] is True
    assert live["n_matched"] == 15
    assert live["delta"] == 0.011
    assert live["ci"] == [0.002, 0.02]
    assert "error" not in live


def test_per_trial_verdict_isolation(monkeypatch) -> None:
    """One broken trial degrades ITS live block to {error} — the rest still score."""
    db = _GateDb(
        [
            _trial_row(trial_id=1, model_id="broken_challenger"),
            _trial_row(trial_id=2, model_id="equities_v8"),
        ]
    )

    def _confirm(db, *, domain, challenger_id, challenger_version, config=None):
        if challenger_id == "broken_challenger":
            raise RuntimeError("scoreboard join exploded")
        return _lc(challenger_id, challenger_version, domain)

    monkeypatch.setattr(pc_mod, "live_confirmation", _confirm)
    trials = build_gate_trials(db)
    assert len(trials) == 2
    by_id = {t["model_id"]: t for t in trials}
    assert by_id["broken_challenger"]["live"] == {"error": "scoreboard join exploded"}
    # The broken trial keeps its identity + frozen thresholds (only the verdict failed).
    assert by_id["broken_challenger"]["frozen_thresholds"]["min_n"] == 12
    assert by_id["equities_v8"]["live"]["decision"] == PASS_NON_INFERIORITY


def test_promotion_gates_payload_shape(monkeypatch) -> None:
    db = _GateDb([_trial_row(trial_id=1, model_id="equities_v8")])
    monkeypatch.setattr(
        pc_mod,
        "live_confirmation",
        lambda db, *, domain, challenger_id, challenger_version, config=None: _lc(
            challenger_id, challenger_version, domain
        ),
    )
    payload = promotion_gates(db)
    assert payload["count"] == 1
    assert len(payload["trials"]) == 1
    assert payload["generated_at"]
    assert "error" not in payload


def test_promotion_gates_soft_fails_on_registry_read_error() -> None:
    payload = promotion_gates(_GateDb([], raise_on_select=True))
    assert payload["trials"] == []
    assert payload["count"] == 0
    assert "PG down" in payload["error"]


def test_promotion_gates_empty_registry_is_honest_empty() -> None:
    payload = promotion_gates(_GateDb([]))
    assert payload["trials"] == []
    assert payload["count"] == 0
    assert "error" not in payload
