"""Binary ledger paired comparison (WS1 PR-3): mlb/nfl/nhl/economics.

Pins: per-contract Brier pairing keyed on the FULL (model_id, model_version)
tuple, the delta sign convention (positive = challenger better), the
information-set fairness predicate (challenger.predicted_at must be <= the
game-start-guarded incumbent row's), the correlated-bet event dedup, outcome
integrity, self-comparison refusal, empty→None vs thin→INSUFFICIENT, the
fail-closed unparseable-since path, and the SQL-level exclusion predicates
(quarantined / is_backtest / record_only rows admitted).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sibyl.monitoring.scoreboard_pairs import (
    BINARY_LEDGER_DOMAINS,
    BINARY_LEDGER_METRIC_KIND,
    SELF_COMPARISON_REASON,
    PairedComparison,
    PairedComparisonConfig,
    binary_paired_comparison_ledger,
)

_T0 = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
_SETTLE = _T0 + timedelta(hours=8)


class FakeBinaryDb:
    """Dispatch rows by (model_id, model_version); simulate the since bounds."""

    def __init__(self, rows_by_identity: dict[tuple[str, int], list[dict[str, Any]]]) -> None:
        self.rows_by_identity = rows_by_identity
        self.queries: list[str] = []

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        assert "alpha_event_ledger" in query
        assert params is not None
        self.queries.append(query)
        model_id, model_version, _domain = params[0], params[1], params[2]
        rows = list(self.rows_by_identity.get((model_id, int(model_version)), []))
        if "predicted_at >=" in query:
            since = params[3]
            rows = [r for r in rows if r["predicted_at"] >= since and r["settled_at"] >= since]
        return rows


def _row(
    cid: str,
    prob: float,
    outcome: bool,
    *,
    event: str | None = None,
    predicted_at: datetime = _T0,
    settled_at: datetime = _SETTLE,
) -> dict[str, Any]:
    return {
        "contract_id": cid,
        "event_ticker": event or f"EV-{cid}",
        "predicted_prob": prob,
        "outcome": outcome,
        "predicted_at": predicted_at,
        "settled_at": settled_at,
    }


_CHAL = ("mlb_challenger", 2)
_INC = ("mlb_20260712", 1)


def _run(db, *, domain="mlb", min_n=2, since=None, config=None):
    return binary_paired_comparison_ledger(
        db,
        domain=domain,
        challenger=_CHAL,
        incumbent=_INC,
        since=since,
        min_n=min_n,
        config=config or PairedComparisonConfig(bootstrap_n=200, bootstrap_seed=7),
    )


def test_pairs_and_brier_delta_sign_positive_when_challenger_better():
    # Outcome YES: challenger p=0.8 (brier 0.04) vs incumbent p=0.6 (brier 0.16)
    # → delta = 0.16 − 0.04 = +0.12 per contract (positive = challenger better).
    db = FakeBinaryDb(
        {
            _CHAL: [_row("C1", 0.8, True), _row("C2", 0.8, True), _row("C3", 0.8, True)],
            _INC: [_row("C1", 0.6, True), _row("C2", 0.6, True), _row("C3", 0.6, True)],
        }
    )
    pc = _run(db)
    assert isinstance(pc, PairedComparison)
    assert pc.sufficient and pc.n_matched == 3
    assert pc.metric_kind == BINARY_LEDGER_METRIC_KIND
    assert pc.higher_is_better is False
    assert pc.mean_delta == pytest.approx(0.12)
    assert pc.verdict_inputs["source"] == "alpha_ledger"


def test_one_sided_contracts_counted_not_paired():
    db = FakeBinaryDb(
        {
            _CHAL: [_row("C1", 0.7, True), _row("C2", 0.7, True), _row("ONLY-CHAL", 0.9, True)],
            _INC: [_row("C1", 0.6, True), _row("C2", 0.6, True), _row("ONLY-INC", 0.5, False)],
        }
    )
    pc = _run(db)
    assert pc.n_matched == 2
    assert pc.verdict_inputs["n_challenger_only_contracts"] == 1
    assert pc.verdict_inputs["n_incumbent_only_contracts"] == 1


def test_outcome_mismatch_dropped_and_counted():
    db = FakeBinaryDb(
        {
            _CHAL: [_row("C1", 0.7, True), _row("C2", 0.7, True), _row("BAD", 0.7, True)],
            _INC: [_row("C1", 0.6, True), _row("C2", 0.6, True), _row("BAD", 0.6, False)],
        }
    )
    pc = _run(db)
    assert pc.n_matched == 2
    assert pc.verdict_inputs["n_outcome_mismatch"] == 1


def test_lookahead_fairness_challenger_later_than_incumbent_dropped():
    """The fairness predicate: a challenger row recorded AFTER the (game-start-
    guarded) incumbent row is inadmissible — unprovable pre-game."""
    late = _T0 + timedelta(hours=2)
    db = FakeBinaryDb(
        {
            _CHAL: [
                _row("C1", 0.7, True),
                _row("C2", 0.7, True),
                _row("LATE", 0.99, True, predicted_at=late),
            ],
            _INC: [
                _row("C1", 0.6, True),
                _row("C2", 0.6, True),
                _row("LATE", 0.6, True, predicted_at=_T0),
            ],
        }
    )
    pc = _run(db)
    assert pc.n_matched == 2
    assert pc.verdict_inputs["n_lookahead_risk_dropped"] == 1


def test_event_dedup_keeps_one_contract_per_event():
    """Kalshi two-sided listing: both sides of one game must not double-count."""
    db = FakeBinaryDb(
        {
            _CHAL: [
                _row("G1-AAA", 0.7, True, event="G1"),
                _row("G1-BBB", 0.3, False, event="G1"),
                _row("G2-AAA", 0.7, True, event="G2"),
            ],
            _INC: [
                _row("G1-AAA", 0.6, True, event="G1"),
                _row("G1-BBB", 0.4, False, event="G1"),
                _row("G2-AAA", 0.6, True, event="G2"),
            ],
        }
    )
    pc = _run(db)
    assert pc.n_matched == 2  # one per event
    assert pc.verdict_inputs["n_event_dedup_dropped"] == 1


def test_self_comparison_refused_on_full_tuple_only():
    db = FakeBinaryDb(
        {
            ("m", 1): [_row("C1", 0.7, True), _row("C2", 0.7, True)],
            ("m", 2): [_row("C1", 0.6, True), _row("C2", 0.6, True)],
        }
    )
    same = binary_paired_comparison_ledger(
        db, domain="mlb", challenger=("m", 1), incumbent=("m", 1), min_n=2
    )
    assert same is not None and not same.sufficient
    assert same.verdict_inputs.get("reason") == SELF_COMPARISON_REASON
    # Distinct versions of one lineage are DISTINCT identities — they pair.
    diff = binary_paired_comparison_ledger(
        db, domain="mlb", challenger=("m", 2), incumbent=("m", 1), min_n=2
    )
    assert diff is not None and diff.sufficient and diff.n_matched == 2


def test_empty_returns_none_thin_returns_insufficient():
    assert _run(FakeBinaryDb({})) is None
    db = FakeBinaryDb({_CHAL: [_row("C1", 0.7, True)], _INC: [_row("C1", 0.6, True)]})
    pc = _run(db, min_n=5)
    assert pc is not None and not pc.sufficient and pc.n_matched == 1


def test_unparseable_since_fails_closed():
    db = FakeBinaryDb({_CHAL: [_row("C1", 0.7, True)], _INC: [_row("C1", 0.6, True)]})
    pc = _run(db, since="not-a-timestamp")
    assert pc is not None and not pc.sufficient
    assert pc.verdict_inputs.get("reason") == "invalid_since_timestamp"


def test_since_bounds_exclude_pre_registration_rows():
    since = _T0 + timedelta(days=1)
    fresh = _T0 + timedelta(days=2)
    db = FakeBinaryDb(
        {
            _CHAL: [
                _row("OLD", 0.7, True),  # pre-registration — must not count
                _row("N1", 0.7, True, predicted_at=fresh, settled_at=fresh),
                _row("N2", 0.7, True, predicted_at=fresh, settled_at=fresh),
            ],
            _INC: [
                _row("OLD", 0.6, True),
                _row("N1", 0.6, True, predicted_at=fresh, settled_at=fresh),
                _row("N2", 0.6, True, predicted_at=fresh, settled_at=fresh),
            ],
        }
    )
    pc = _run(db, since=since)
    assert pc.n_matched == 2


def test_sql_carries_exclusion_predicates():
    db = FakeBinaryDb(
        {
            _CHAL: [_row("C1", 0.7, True), _row("C2", 0.7, True)],
            _INC: [_row("C1", 0.6, True), _row("C2", 0.6, True)],
        }
    )
    _run(db)
    chal_sql, inc_sql = db.queries[0], db.queries[1]
    for sql in (chal_sql, inc_sql):
        assert "NOT COALESCE(quarantined, FALSE)" in sql
        assert "NOT is_backtest" in sql
    # CHALLENGER side must NOT exclude record_only (cohort mirror rows are
    # record_only by construction); the INCUMBENT side MUST (a model promoted
    # without a version bump keeps its challenger-era mirror rows — they must
    # not shadow its production records).
    assert "record_only" not in chal_sql
    assert "NOT COALESCE(record_only, FALSE)" in inc_sql


def test_single_date_cluster_is_low_sample_no_ci():
    """All pairs on ONE settle date: no honest CI is computable — low_sample."""
    db = FakeBinaryDb(
        {
            _CHAL: [_row(f"C{i}", 0.8, True) for i in range(4)],
            _INC: [_row(f"C{i}", 0.6, True) for i in range(4)],
        }
    )
    pc = _run(db)
    assert pc.sufficient and pc.n_matched == 4
    assert pc.delta_ci_low is None and pc.delta_ci_high is None
    assert pc.low_sample is True
    assert pc.verdict_inputs["n_date_clusters"] == 1
    assert pc.verdict_inputs["bootstrap"] == "date_cluster"


def test_multi_date_clusters_compute_ci():
    """Pairs spread across dates: the date-cluster bootstrap yields a CI."""
    days = [_SETTLE + timedelta(days=k) for k in range(4)]
    db = FakeBinaryDb(
        {
            _CHAL: [_row(f"C{i}", 0.8, True, settled_at=days[i % 4]) for i in range(8)],
            _INC: [_row(f"C{i}", 0.6, True, settled_at=days[i % 4]) for i in range(8)],
        }
    )
    pc = _run(db)
    assert pc.sufficient and pc.n_matched == 8
    assert pc.verdict_inputs["n_date_clusters"] == 4
    assert pc.delta_ci_low is not None and pc.delta_ci_high is not None
    # Identical deltas everywhere → a degenerate (point) CI at +0.12.
    assert pc.delta_ci_low == pytest.approx(0.12)
    assert pc.delta_ci_high == pytest.approx(0.12)
    assert pc.low_sample is False


def test_unsupported_domain_raises():
    with pytest.raises(ValueError, match="unsupported domain"):
        binary_paired_comparison_ledger(
            FakeBinaryDb({}), domain="weather", challenger=_CHAL, incumbent=_INC
        )
    assert "weather" not in BINARY_LEDGER_DOMAINS


def test_numerically_identical_briers_refused_not_passed():
    """#35's guard, binary flavor: if a sports path ever collapses to a shared
    forecast (the crypto-ladder class), Δ≡0 must refuse — never auto-pass."""
    from sibyl.monitoring.scoreboard_pairs import NUMERICAL_IDENTITY_REASON

    db = FakeBinaryDb(
        {
            _CHAL: [_row("C1", 0.7, True), _row("C2", 0.4, False), _row("C3", 0.55, True)],
            _INC: [_row("C1", 0.7, True), _row("C2", 0.4, False), _row("C3", 0.55, True)],
        }
    )
    pc = _run(db)
    assert pc is not None and not pc.sufficient
    assert pc.verdict_inputs["reason"] == NUMERICAL_IDENTITY_REASON
    assert pc.verdict_inputs["max_abs_delta"] == 0.0
    assert pc.n_matched == 3
