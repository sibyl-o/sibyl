"""A gate must be able to see WHICH scored forecasts the book actually traded.

Crypto ran 48 days with a healthy-looking series while its trader logged approvals
every cycle and recorded none of them. Nothing in the scoreboard's output said the
cohort had never been acted on, because nothing measured it.

Two things are surfaced here, and they are only useful together:

* `acted_contracts` — settled contracts in the series' own window with any
  approval. Aggregated per contract with `bool_or`, NEVER summed: a contract can
  carry many rows (one crypto contract was measured with 85 open at once) and
  `approval_count` is per-row, so a SUM reports a multiple of the real decisions.
* `ledger_unmatched_approvals` — approvals that found no row to count against.
  Without it, `acted_contracts` is a number with no error bar. Crypto's ladder
  writes at END of cycle while approvals fire DURING it, so a contract's first
  tracked cycle has no row — and those losses land on new listings, where
  mispricings cluster. A non-zero count means the cohort is CENSORED, not smaller.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.monitoring.scoreboard import _ACTED_CONTRACTS_COUNT, ScoreboardSubscriber


class _Ledger:
    def __init__(self, **counters: int) -> None:
        for k, v in counters.items():
            setattr(self, k, v)


class _Db:
    def __init__(self, n: int | None = 7, raises: bool = False) -> None:
        self.n, self.raises = n, raises
        self.calls: list[tuple[str, tuple]] = []

    def fetch_all_dicts(self, sql: str, params: tuple) -> Any:
        self.calls.append((sql, params))
        if self.raises:
            raise RuntimeError("boom")
        return [] if self.n is None else [{"n": self.n}]


class TestLedgerHealthIsSurfaced:
    """The handle has been passed since factory.py:132 and the counters have
    existed since PR-2 — but nothing read them, and the comment beside the call
    site said "(when wired)". This is that wire."""

    def test_counters_appear_when_the_ledger_is_wired(self):
        sb = ScoreboardSubscriber(
            ledger=_Ledger(
                unmatched_approvals=3, unmatched_settlements=1, skipped_missing_identity=0
            )
        )
        health = sb._ledger_health()
        assert health["ledger_unmatched_approvals"] == 3
        assert health["ledger_unmatched_settlements"] == 1
        assert health["ledger_skipped_missing_identity"] == 0

    def test_no_ledger_means_no_keys_rather_than_zeros(self):
        """Omission says "not measured"; a zero would claim "measured, none lost"."""
        assert ScoreboardSubscriber(ledger=None)._ledger_health() == {}

    def test_a_ledger_missing_a_counter_omits_only_that_key(self):
        """An older ledger without the new counter must not break the wire."""
        health = ScoreboardSubscriber(ledger=_Ledger(unmatched_settlements=2))._ledger_health()
        assert health == {"ledger_unmatched_settlements": 2}


class TestActedCohortCount:
    def _sb(self, db: Any) -> ScoreboardSubscriber:
        return ScoreboardSubscriber(db=db)

    def test_it_reports_the_count(self):
        assert self._sb(_Db(n=7))._acted_contract_count("m", 0, "crypto") == 7

    def test_zero_and_unmeasured_are_DIFFERENT(self):
        """0 = the book traded none of them, which is crypto's 48-day state.
        None = nobody looked. Rendering them the same is how that went unseen."""
        assert self._sb(_Db(n=0))._acted_contract_count("m", 0, "crypto") == 0
        assert self._sb(None)._acted_contract_count("m", 0, "crypto") is None

    def test_a_query_failure_is_unmeasured_not_zero(self):
        assert self._sb(_Db(raises=True))._acted_contract_count("m", 0, "crypto") is None

    def test_it_aggregates_per_contract_and_never_sums(self):
        db = _Db()
        self._sb(db)._acted_contract_count("m", 0, "crypto")
        sql, _ = db.calls[0]
        assert "GROUP BY contract_id" in sql and "bool_or(approval_count > 0)" in sql
        assert "sum(" not in sql.lower(), (
            "summing a per-row counter reports a multiple of the real decisions"
        )

    def test_it_scores_the_same_population_as_the_series(self):
        """Settled, non-backtest, non-quarantined — or the fraction is of some
        other cohort than the one the gate is reading."""
        assert "settled_at IS NOT NULL" in _ACTED_CONTRACTS_COUNT
        assert "is_backtest" in _ACTED_CONTRACTS_COUNT
        assert "quarantined" in _ACTED_CONTRACTS_COUNT


@pytest.mark.integration
def test_acted_cohort_against_real_pg():
    """Two settled contracts, one traded. The fake above cannot prove the SQL."""
    from sibyl.db import SibylDatabase
    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    try:
        db = SibylDatabase.from_env()
        db.execute_returning("SELECT 1", ())
    except Exception:  # noqa: BLE001
        pytest.skip("no reachable Postgres")

    mid = "TEST-acted-cohort-066"
    acted, passed = "TEST-ACTED-A", "TEST-ACTED-B"
    now = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)
    db.execute("DELETE FROM alpha_event_ledger WHERE contract_id IN (%s, %s)", (acted, passed))
    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'crypto', 0, '/tmp/acted', 'experimental') "
            "ON CONFLICT (model_id) DO NOTHING",
            (mid,),
        )
        for cid, prob in ((acted, 0.6), (passed, 0.4)):
            db.execute(
                "INSERT INTO alpha_event_ledger "
                "(prediction_id, model_id, model_version, domain, contract_id, predicted_prob, "
                " predicted_at, side_known, settled_at, outcome, approval_count) "
                "VALUES (gen_random_uuid(), %s, 0, 'crypto', %s, %s, %s, TRUE, %s, TRUE, %s)",
                (mid, cid, prob, now, now, 3 if cid == acted else 0),
            )

        sb = ScoreboardSubscriber(db=db, ledger=AlphaEventLedger(db=db))
        n = sb._acted_contract_count(mid, 0, "crypto")
        assert n == 1, (
            f"expected exactly ONE acted contract, got {n} — approval_count=3 on one "
            "contract must count as one traded contract, not three"
        )
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE contract_id IN (%s, %s)", (acted, passed))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))
