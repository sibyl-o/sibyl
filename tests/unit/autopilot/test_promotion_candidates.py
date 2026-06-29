"""Tests for the operator promotion-verdict surface + override ledgers (ADR-021 PR-D).

Covers the pure decision helpers (backtest layer, headline reduction, familywise
warning), the override-audit write/read (against a fake DB), and the combined
surface assembly (candidates + ledger + overrides) with a fake registry + a
monkeypatched live verdict.
"""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.autopilot import promotion_candidates as pc_mod
from sibyl.autopilot.live_confirmation import (
    FAIL_DEGRADATION,
    INSUFFICIENT,
    PASS_SUPERIORITY,
    LiveConfirmation,
)
from sibyl.autopilot.promotion_candidates import (
    HEADLINE_ADVISE_HOLD,
    HEADLINE_ADVISE_READY,
    HEADLINE_BLOCK,
    backtest_layer,
    build_ledger,
    familywise_warning,
    headline_verdict,
    is_live_override,
    promotion_candidates,
    read_operator_overrides,
    record_operator_override,
)

# ── fakes ────────────────────────────────────────────────────────────────────


def _lc(
    *, verdict: str, passed: bool, pre_registered: bool = True, **over: Any
) -> LiveConfirmation:
    base: dict[str, Any] = {
        "domain": "equities",
        "challenger_id": "equities_v8",
        "challenger_version": 8,
        "incumbent_id": "equities_v7",
        "incumbent_version": 7,
        "metric_kind": "rank_ic",
        "verdict": verdict,
        "stage": "superiority",
        "passed": passed,
        "pre_registered": pre_registered,
        "n_matched": 30,
        "n_dropped_universe_mismatch": 2,
        "mismatch_frac": 0.0625,
        "mean_delta": 0.012,
        "delta_ci_low": 0.006,
        "delta_ci_high": 0.018,
        "low_sample": False,
        "min_n": 12,
        "superiority_n": 26,
        "reason": f"{verdict} reason",
    }
    base.update(over)
    return LiveConfirmation(**base)


class _Entry:
    def __init__(
        self, model_id: str, domain: str, version: int, status: str, metrics: dict[str, Any]
    ):
        self.model_id = model_id
        self.domain = domain
        self.version = version
        self.status = status
        self.metrics = metrics


class _FakeRegistry:
    def __init__(self, entries: list[_Entry]):
        self._entries = {e.model_id: e for e in entries}

    def list_all(self, domain: str | None = None, status: str | None = None) -> list[_Entry]:
        out = list(self._entries.values())
        if status:
            out = [e for e in out if e.status == status]
        return out

    def get(self, model_id: str) -> _Entry | None:
        return self._entries.get(model_id)

    def get_production(self, domain: str) -> _Entry | None:
        for e in self._entries.values():
            if e.domain == domain and e.status == "production":
                return e
        return None


class _FakeDb:
    """Captures execute_returning + serves canned select rows."""

    def __init__(
        self,
        *,
        trial_rows: list[dict[str, Any]] | None = None,
        override_rows: list[dict[str, Any]] | None = None,
        next_id: int = 1,
    ):
        self.trial_rows = trial_rows or []
        self.override_rows = override_rows or []
        self.inserts: list[tuple[str, Any]] = []
        self._next_id = next_id

    def execute_returning(self, query: str, params: Any = None) -> tuple[Any, ...] | None:
        self.inserts.append((query, params))
        rid = self._next_id
        self._next_id += 1
        return (rid,)

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        if "promotion_trial_registry" in query:
            return list(self.trial_rows)
        if "operator_override_audit" in query:
            return list(self.override_rows)
        return []

    def fetch_one_dict(self, query: str, params: Any = None) -> dict[str, Any] | None:
        return None


# ── backtest layer ──────────────────────────────────────────────────────────


def test_backtest_layer_canary_deltas() -> None:
    bt = backtest_layer(
        {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
        {"ic": 0.12, "sharpe": 1.1, "hit_rate": 0.55},
    )
    assert bt["canary_deltas"]["ic"] == pytest.approx(0.2)
    assert bt["canary_deltas"]["sharpe"] == pytest.approx(0.1)
    assert bt["canary_deltas"]["hit_rate"] == pytest.approx(0.0)
    # No DSR inputs → display mode reports None + passes (never fabricates a fail).
    assert bt["dsr"] is None
    assert bt["overfit_pass"] is True


def test_backtest_layer_overfit_fail_on_pbo() -> None:
    # PBO gate bites once selection is real (n_trials > 1).
    bt = backtest_layer({}, {"pbo": 0.8, "n_trials": 5})
    assert bt["pbo"] == pytest.approx(0.8)
    assert bt["overfit_pass"] is False


# ── headline reduction ──────────────────────────────────────────────────────


def test_headline_block_on_live_fail() -> None:
    lc = _lc(verdict=FAIL_DEGRADATION, passed=False)
    bt = backtest_layer({}, {})
    headline, why = headline_verdict(lc, bt)
    assert headline == HEADLINE_BLOCK
    assert "live evidence blocks" in why


def test_headline_block_on_overfit_even_when_live_passes() -> None:
    lc = _lc(verdict=PASS_SUPERIORITY, passed=True)
    bt = backtest_layer({}, {"pbo": 0.9, "n_trials": 8})
    headline, why = headline_verdict(lc, bt)
    assert headline == HEADLINE_BLOCK
    assert "overfitting" in why


def test_headline_ready_on_live_pass() -> None:
    lc = _lc(verdict=PASS_SUPERIORITY, passed=True)
    headline, why = headline_verdict(lc, backtest_layer({}, {}))
    assert headline == HEADLINE_ADVISE_READY


def test_headline_hold_on_insufficient() -> None:
    lc = _lc(verdict=INSUFFICIENT, passed=False)
    headline, why = headline_verdict(lc, backtest_layer({}, {}))
    assert headline == HEADLINE_ADVISE_HOLD


def test_headline_hold_when_no_live_verdict() -> None:
    headline, why = headline_verdict(None, backtest_layer({}, {}))
    assert headline == HEADLINE_ADVISE_HOLD
    assert "not consulted" in why


def test_is_live_override() -> None:
    assert is_live_override(_lc(verdict=FAIL_DEGRADATION, passed=False)) is True
    assert is_live_override(_lc(verdict=INSUFFICIENT, passed=False)) is True
    assert is_live_override(_lc(verdict=PASS_SUPERIORITY, passed=True)) is False
    assert is_live_override(None) is False


# ── familywise warning ──────────────────────────────────────────────────────


def test_familywise_warning_math() -> None:
    fw = familywise_warning(4, 0.95)
    assert fw["n_challengers"] == 4
    assert fw["per_comparison_alpha"] == pytest.approx(0.05)
    assert fw["expected_false_passes"] == pytest.approx(0.2)
    assert fw["advisory"] is True

    fw2 = familywise_warning(20, 0.95)
    assert fw2["expected_false_passes"] == pytest.approx(1.0)

    # Degenerate / empty.
    assert familywise_warning(0, 0.95)["expected_false_passes"] == 0.0


# ── override audit (write + read) ───────────────────────────────────────────


def test_record_operator_override_inserts_and_returns_id() -> None:
    db = _FakeDb(next_id=42)
    oid = record_operator_override(
        db,
        model_id="equities_v8",
        model_version=8,
        domain="equities",
        live_verdict=FAIL_DEGRADATION,
        justification="risk-accepted: regime shift expected to favour challenger",
        live_reason="challenger meaningfully degrades",
        operator="dro",
    )
    assert oid == 42
    assert len(db.inserts) == 1
    query, params = db.inserts[0]
    assert "operator_override_audit" in query
    assert params[0] == "equities_v8"
    assert params[5].startswith("risk-accepted")
    assert params[6] == "dro"


def test_record_operator_override_refuses_empty_justification() -> None:
    db = _FakeDb()
    with pytest.raises(ValueError, match="justification"):
        record_operator_override(
            db,
            model_id="equities_v8",
            model_version=8,
            domain="equities",
            live_verdict=INSUFFICIENT,
            justification="   ",
        )
    assert db.inserts == []  # nothing recorded


def test_read_operator_overrides_shapes_rows() -> None:
    db = _FakeDb(
        override_rows=[
            {
                "override_id": 7,
                "model_id": "equities_v8",
                "model_version": 8,
                "domain": "equities",
                "live_verdict": INSUFFICIENT,
                "live_reason": "too thin",
                "justification": "operator override",
                "operator": "dro",
                "overridden_at": "2026-06-28T12:00:00+00:00",
            }
        ]
    )
    rows = read_operator_overrides(db, limit=10)
    assert len(rows) == 1
    assert rows[0]["override_id"] == 7
    assert rows[0]["justification"] == "operator override"


# ── combined surface ────────────────────────────────────────────────────────


def test_promotion_candidates_combines_layers(monkeypatch: pytest.MonkeyPatch) -> None:
    shadow = _Entry("equities_v8", "equities", 8, "shadow_production", {"ic": 0.12, "sharpe": 1.1})
    prod = _Entry("equities_v7", "equities", 7, "production", {"ic": 0.10, "sharpe": 1.0})
    registry = _FakeRegistry([shadow, prod])

    db = _FakeDb(
        trial_rows=[
            {
                "model_id": "equities_v8",
                "model_version": 8,
                "domain": "equities",
                "metric_kind": "rank_ic",
                "min_n": 12,
                "superiority_n": 26,
                "epsilon_degradation": 0.01,
                "margin": 0.005,
                "max_mismatch_frac": 0.5,
                "incumbent_id": "equities_v7",
                "incumbent_version": 7,
                "registered_at": "2026-06-01T00:00:00+00:00",
            }
        ]
    )

    # Monkeypatch the live verdict so the surface assembly is deterministic
    # (live_confirmation itself is covered by test_live_confirmation.py).
    monkeypatch.setattr(
        pc_mod,
        "live_confirmation",
        lambda *a, **k: _lc(verdict=PASS_SUPERIORITY, passed=True),
    )

    out = promotion_candidates(db, registry)

    assert len(out["candidates"]) == 1
    cand = out["candidates"][0]
    assert cand["model_id"] == "equities_v8"
    assert cand["headline"] == HEADLINE_ADVISE_READY
    assert cand["backtest"]["canary_deltas"]["ic"] == pytest.approx(0.2)
    assert cand["live"]["verdict"] == PASS_SUPERIORITY
    assert cand["frozen_thresholds"]["min_n"] == 12

    # Ledger: the trial maps to the shadow's current status → "held".
    assert len(out["ledger"]) == 1
    assert out["ledger"][0]["outcome"] == "held"
    assert out["ledger"][0]["incumbent_id"] == "equities_v7"

    # Familywise: 1 active (pre-registered) challenger.
    assert out["familywise"]["n_challengers"] == 1
    assert "generated_at" in out


def test_build_ledger_outcome_mapping() -> None:
    promoted = _Entry("c_promoted", "equities", 9, "production", {})
    registry = _FakeRegistry([promoted])
    db = _FakeDb(
        trial_rows=[
            {
                "model_id": "c_promoted",
                "model_version": 9,
                "domain": "equities",
                "metric_kind": "rank_ic",
                "min_n": 12,
                "superiority_n": 26,
                "epsilon_degradation": 0.01,
                "margin": 0.005,
                "max_mismatch_frac": 0.5,
                "incumbent_id": "equities_v7",
                "incumbent_version": 7,
                "registered_at": "2026-06-01T00:00:00+00:00",
            },
            {
                "model_id": "c_missing",
                "model_version": 3,
                "domain": "equities",
                "metric_kind": "rank_ic",
                "min_n": 12,
                "superiority_n": 26,
                "epsilon_degradation": 0.01,
                "margin": 0.005,
                "max_mismatch_frac": 0.5,
                "incumbent_id": "equities_v7",
                "incumbent_version": 7,
                "registered_at": "2026-05-01T00:00:00+00:00",
            },
        ]
    )
    ledger = build_ledger(db, registry)
    by_id = {r["model_id"]: r for r in ledger}
    assert by_id["c_promoted"]["outcome"] == "promoted"
    # A trial whose model is no longer in the registry → unknown (surfaced, not dropped).
    assert by_id["c_missing"]["outcome"] == "unknown"
