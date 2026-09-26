"""Unit tests for the ADR-021 Phase-1 alpha event ledger (PR-1).

Covers the real path: two-phase write (open row → settled back-fill matched by
prediction_id), replay dedup, the is_backtest gate, gross-vs-net cost handling,
feature_set_id determinism, provenance mint, and the SettlementEvent
serialize/deserialize + JSONL-replay round-trips (guarding the strike_type-style
field-strip trap, datetime flavor for opened_at).

These run DB-free via an in-memory FakeDb that models ``alpha_event_ledger``
semantically, so they execute in CI (no devdb). A separate integration-marked
test exercises real PG.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import (
    MARKET_PRICE_UNKNOWN_KEY,
    AlphaEventLedger,
    feature_set_id,
    kalshi_fee_cents,
    mint_signal_provenance,
)
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal


@pytest.fixture(autouse=True)
def _neutralize_ambient_db(request, monkeypatch):
    """Keep this DB-free unit file hermetic w.r.t. the ambient ``get_db()`` singleton.

    Every real unit test here injects an explicit in-memory ``db=`` (``FakeDb`` / ``_DB``),
    so ``AlphaEventLedger._db_explicit`` wins and ``get_db()`` is never consulted. The
    exception is the ``*_fail_soft_on_no_db`` tests, which pass ``db=None`` to exercise
    the fail-soft path — but the ``_db`` property then auto-resolves the shared
    ``get_db()`` singleton (``SibylDatabase.from_env()``). On a box running the flywheel
    that resolves a POPULATED local Postgres (``.env``), so "no DB" reads real rows and
    the ``== []`` / ``== 0`` assert fails — deterministic here, green in CI (which has no
    reachable DB). Force ``get_db()`` unavailable so ``db=None`` genuinely means "no DB"
    on every host: the ``_db`` property catches the error and yields ``None``.

    Skipped for ``@pytest.mark.integration`` (the real-PG tests below legitimately hit
    devdb via ``get_db()``). Mirrors the autouse-hermetic pattern in ``tests/conftest.py``
    (``_scrub_external_credentials`` / ``_neutralize_operational_flags``).
    """
    if request.node.get_closest_marker("integration") is not None:
        return
    import sibyl.db

    def _unavailable():
        raise RuntimeError("ambient DB neutralized for DB-free unit tests")

    monkeypatch.setattr(sibyl.db, "get_db", _unavailable)


# ── In-memory FakeDb modelling alpha_event_ledger ──────────────────────────


class FakeDb:
    """Minimal in-memory model of the ``alpha_event_ledger`` table.

    Interprets exactly the queries the ledger issues (INSERT … ON CONFLICT,
    UPDATE … RETURNING by prediction_id / natural key, the settlement-only
    existence SELECT). Rows are dicts keyed by ``prediction_id``.
    """

    # SET clause column order in mark_settled (must mirror the ledger SQL).
    _SETTLE_COLS = (
        "outcome",
        "settled_price_cents",
        "gross_pnl_cents",
        "cost_cents",
        "realized_pnl_cents",
        "settled_at",
        "settle_reason",
        "time_to_resolution_hours",
        "realized_value",  # ADR-021 #52-weather (DECISION 1)
    )

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.execute_calls = 0
        self.execute_returning_calls = 0

    @staticmethod
    def _insert_columns(query: str) -> list[str]:
        m = re.search(r"alpha_event_ledger\s*\((.*?)\)\s*VALUES", query, re.DOTALL)
        assert m, f"could not parse INSERT columns from: {query}"
        return [c.strip() for c in m.group(1).split(",")]

    def _natural_key_exists(self, row: dict[str, Any]) -> bool:
        key = (row["model_id"], row["model_version"], row["contract_id"], row["predicted_at"])
        return any(
            (r["model_id"], r["model_version"], r["contract_id"], r["predicted_at"]) == key
            for r in self.rows.values()
        )

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        self.execute_calls += 1
        params = params or ()
        if query.lstrip().startswith("INSERT INTO alpha_event_ledger"):
            cols = self._insert_columns(query)
            row = dict(zip(cols, params, strict=True))
            row.setdefault("settled_at", None)
            if "ON CONFLICT" in query and self._natural_key_exists(row):
                return  # DO NOTHING
            self.rows[row["prediction_id"]] = row
            return
        raise AssertionError(f"unexpected execute query: {query}")

    @staticmethod
    def _row_open_for(q: str, row: dict[str, Any]) -> bool:
        """Mirror the ledger's open_clause: an open row always matches; a row the settle
        sweep settled observe-only matches ONLY when the query carries the upgrade variant
        (non-forecast settles upgrade, forecast never overwrites — the panel's
        cross-book-race landmine, re-key 2026-07-01). The variant is the ledger's own
        `_SWEEP_SETTLED_UPGRADEABLE` fragment (#2353), whose SQL is pinned on a real
        database in tests/integration/test_upgrade_clause_pg.py; this evaluates it."""
        if "settled_at IS NULL" not in q:
            # The ledger dropped its open-row gate altogether. PG would then
            # rewrite ALREADY-SETTLED rows — retro-costing settled history, the
            # exact fabrication the cost producer must never perform. Model that
            # faithfully (match everything) so removing the gate is CAUGHT here;
            # a fake that got stricter when the SQL got looser would stand in for
            # the missing guard and let the regression through.
            return True
        if row.get("settled_at") is None:
            return True
        import sibyl.learning.alpha_event_ledger as ledger_mod

        fragment = ledger_mod._SWEEP_SETTLED_UPGRADEABLE
        if fragment not in q:
            return False
        # The reasons are read from the fragment itself, so the two cannot drift.
        return (
            row.get("settle_reason") in set(re.findall(r"'(\w+)'", fragment))
            and row.get("gross_pnl_cents") == 0
            and row.get("cost_cents") is None
        )

    @staticmethod
    def _apply_settle(q: str, row: dict[str, Any], settle: dict[str, Any]) -> None:
        """Mirror the ledger's SET clause, read from the query text (#2353 round 1): a
        settle without a scalar keeps the row's, and one without a reason keeps only a
        reason in the query's CASE list. A query without the COALESCE writes the params
        as they are, as PG would."""
        new = dict(settle)
        if new["realized_value"] is None and "realized_value=COALESCE(%s, realized_value)" in q:
            new["realized_value"] = row.get("realized_value")
        if new["settle_reason"] is None:
            m = re.search(
                r"settle_reason=COALESCE\(%s, CASE WHEN settle_reason IN \(([^)]*)\) "
                r"THEN settle_reason END\)",
                q,
            )
            if m is not None:
                kept = set(re.findall(r"'(\w+)'", m.group(1)))
                old = row.get("settle_reason")
                new["settle_reason"] = old if old in kept else None
        row.update(new)

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> tuple[Any, ...] | None:
        self.execute_returning_calls += 1
        params = params or ()
        q = query.strip()
        if q.startswith("UPDATE alpha_event_ledger"):
            # Index relative to the settle-field count so a future SET-clause field
            # (e.g. ADR-021 realized_value) shifts the WHERE params automatically.
            _n = len(self._SETTLE_COLS)
            settle = dict(zip(self._SETTLE_COLS, params[:_n], strict=True))
            if "WHERE prediction_id=%s" in q:
                pid = params[_n]
                row = self.rows.get(pid)
                if row is not None and self._row_open_for(q, row):
                    self._apply_settle(q, row, settle)
                    return (pid,)
                return None
            if "WHERE model_id=%s" in q:
                model_id, model_version, contract_id, predicted_at = params[_n : _n + 4]
                for row in self.rows.values():
                    if (
                        self._row_open_for(q, row)
                        and row["model_id"] == model_id
                        and row["model_version"] == model_version
                        and row["contract_id"] == contract_id
                        and row["predicted_at"] == predicted_at
                    ):
                        self._apply_settle(q, row, settle)
                        return (row["prediction_id"],)
                return None
            raise AssertionError(f"unexpected UPDATE: {q}")
        if q.startswith("SELECT 1 FROM alpha_event_ledger"):
            contract_id, settled_at = params[0], params[1]
            for row in self.rows.values():
                if row["contract_id"] == contract_id and row.get("settled_at") == settled_at:
                    return (1,)
            return None
        if q.startswith("INSERT INTO alpha_event_ledger"):
            # settlement-only insert path issued via execute(), not here
            raise AssertionError("settlement-only insert should use execute()")
        raise AssertionError(f"unexpected execute_returning query: {q}")

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        params = params or ()
        q = query.strip()
        # The crash-durable identity recovery SELECT (lookup_open_identity).
        if q.startswith("SELECT prediction_id, model_id, model_version, regime_id"):
            assert "FROM alpha_event_ledger" in q
            assert "settled_at IS NULL" in q
            # As PG would: one param per placeholder, else the driver raises.
            assert q.count("%s") == len(params), (q, params)
            contract_id = params[0]
            # Scoped to the caller's model only when the SQL says so (#2357), so a
            # query that drops the predicate behaves as it would on PG.
            scoped = "model_id = %s" in q
            open_rows = [
                r
                for r in self.rows.values()
                if r["contract_id"] == contract_id
                and r.get("settled_at") is None
                and (not scoped or r["model_id"] == params[1])
            ]
            # ORDER BY predicted_at DESC LIMIT 1 (newest open row first).
            open_rows.sort(key=lambda r: r.get("predicted_at") or "", reverse=True)
            return [
                {
                    "prediction_id": r["prediction_id"],
                    "model_id": r["model_id"],
                    "model_version": r["model_version"],
                    "regime_id": r.get("regime_id"),
                }
                for r in open_rows[:1]
            ]
        raise AssertionError(f"unexpected fetch_all_dicts query: {q}")


# ── Helpers ────────────────────────────────────────────────────────────────


def _make_signal(
    *,
    contract_id: str = "KXNFLGAME-26-KC",
    domain: str = "nfl",
    model_prob: float = 0.62,
    edge_cents: int = 8,
    price_cents: int = 54,
    metadata: dict[str, Any] | None = None,
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=10,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=model_prob,
        confidence=0.8,
        strategy="directional",
        domain=domain,
        metadata=metadata or {},
    )


def _stamped_signal(**kw: Any) -> Signal:
    sig = _make_signal(**kw)
    mint_signal_provenance(sig, model_id="nfl_v3", model_version=3, model_dir=None, regime_id="1")
    return sig


# ── feature_set_id determinism ─────────────────────────────────────────────


def test_feature_set_id_none_when_no_schema(tmp_path):
    # Empty dir → no feature_schema.json → None (carry NULL).
    assert feature_set_id(tmp_path) is None
    assert feature_set_id(None) is None


def test_feature_set_id_deterministic_and_order_sensitive(tmp_path):
    from sibyl.models.feature_schema import (
        FeatureSchema,
        FeatureSpec,
        write_feature_schema,
    )

    d1 = tmp_path / "m1"
    d2 = tmp_path / "m2"
    d3 = tmp_path / "m3"
    feats_a = [FeatureSpec("a", "float"), FeatureSpec("b", "float"), FeatureSpec("c", "float")]
    feats_reordered = [
        FeatureSpec("c", "float"),
        FeatureSpec("b", "float"),
        FeatureSpec("a", "float"),
    ]
    write_feature_schema(d1, FeatureSchema("nfl_v3", "3", list(feats_a)))
    write_feature_schema(d2, FeatureSchema("nfl_v3", "3", list(feats_a)))
    write_feature_schema(d3, FeatureSchema("nfl_v3", "3", list(feats_reordered)))

    fid1 = feature_set_id(d1)
    fid2 = feature_set_id(d2)
    fid3 = feature_set_id(d3)
    assert fid1 is not None
    assert fid1 == fid2  # same ordered names → identical hash
    assert fid1 != fid3  # reordered names → different hash (order-sensitive)
    assert len(fid1) == 64  # sha256 hexdigest


# ── provenance mint ────────────────────────────────────────────────────────


def test_mint_signal_provenance_stamps_metadata():
    sig = _make_signal(metadata={})
    pid = mint_signal_provenance(
        sig,
        model_id="nfl_v3",
        model_version=3,
        model_dir=None,
        regime_id="2",
        challenger_name="chal_x",
    )
    assert sig.metadata["prediction_id"] == pid
    assert sig.metadata["model_id"] == "nfl_v3"
    assert sig.metadata["model_version"] == 3
    assert sig.metadata["regime_id"] == "2"
    assert sig.metadata["challenger_name"] == "chal_x"


def test_mint_idempotent_prediction_id():
    sig = _make_signal(metadata={})
    pid1 = mint_signal_provenance(sig, model_id="nfl_v3", model_version=3)
    pid2 = mint_signal_provenance(sig, model_id="nfl_v3", model_version=3)
    assert pid1 == pid2  # re-stamp keeps the same prediction_id (one prediction)


# ── record_prediction (open row) ───────────────────────────────────────────


def test_record_prediction_writes_open_row():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    pid = ledger.record_prediction(sig, market_price_cents=46)
    assert pid is not None
    assert pid in db.rows
    row = db.rows[pid]
    assert row["model_id"] == "nfl_v3"
    assert row["model_version"] == 3
    assert row["contract_id"] == sig.contract_id
    assert row["predicted_prob"] == pytest.approx(0.62)
    assert row["market_price_cents"] == 46
    assert row["settled_at"] is None  # open
    assert row["is_backtest"] is False


def test_record_prediction_records_forecast_prob_not_traded_side():
    # ADR-021 #24: the ledger records the calibrated P(YES) FORECAST stamped as
    # forecast_prob, NOT signal.model_prob — which after directional.py's NO-side flip
    # is the TRADED-side bet-confidence (1 - forecast). Recording the flipped value is
    # why a crypto partition's recorded Σp ran 4.5–21 (not ~1) and the mlb binary Brier
    # froze on clustered >0.5 confidences.
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    # A NO bet: model_prob = 0.70 (P chosen NO side wins), calibrated forecast = 0.30.
    sig = _stamped_signal(model_prob=0.70, metadata={"forecast_prob": 0.30})
    pid = ledger.record_prediction(sig, market_price_cents=46)
    assert db.rows[pid]["predicted_prob"] == pytest.approx(0.30)  # forecast, not 0.70


def test_record_prediction_falls_back_to_model_prob_without_forecast():
    # Signal paths that never flip already carry the forecast AS model_prob, and older
    # rows have no forecast_prob — fall back to model_prob (back-compat, no double-flip).
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal(model_prob=0.62)  # no forecast_prob in metadata
    pid = ledger.record_prediction(sig, market_price_cents=46)
    assert db.rows[pid]["predicted_prob"] == pytest.approx(0.62)


def test_record_prediction_skips_without_model_identity():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _make_signal(metadata={})  # no model_id/version stamped
    assert ledger.record_prediction(sig) is None
    assert db.rows == {}
    # Panel review: the skip must be VISIBLE (counted), never a silent drop that
    # biases the IC denominator.
    assert ledger.skipped_missing_identity == 1
    ledger.record_prediction(_make_signal(metadata={}))
    assert ledger.skipped_missing_identity == 2


def test_record_prediction_writes_record_only_flag():
    # P1b: record_only tags a full-ladder forecast row (quantity=0, no position)
    # so measurement readers can include it while count/PnL views exclude it.
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    pid = ledger.record_prediction(sig, market_price_cents=46, record_only=True)
    assert pid is not None
    assert db.rows[pid]["record_only"] is True


def test_record_prediction_defaults_record_only_false():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    pid = ledger.record_prediction(sig, market_price_cents=46)
    assert pid is not None
    assert db.rows[pid]["record_only"] is False


def test_record_prediction_idempotent_on_natural_key():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    ledger.record_prediction(sig)
    # A second, distinct prediction_id but identical natural key → DO NOTHING.
    sig2 = _make_signal(metadata=dict(sig.metadata))
    sig2.metadata["prediction_id"] = "different_pid"
    sig2.created_at = sig.created_at  # same predicted_at
    ledger.record_prediction(sig2)
    assert len(db.rows) == 1


# ── mark_settled: the two-phase join ───────────────────────────────────────


def _settlement_for(
    sig: Signal,
    *,
    pnl: int,
    outcome: bool = True,
    cost: int | None = None,
    quantity: int | None = None,
) -> SettlementEvent:
    meta = sig.metadata
    return SettlementEvent(
        contract_id=sig.contract_id,
        predicted_prob=sig.model_prob,
        outcome=outcome,
        realized_pnl_cents=pnl,
        side=sig.side.value,
        domain=sig.domain,
        settled_at=datetime.now(UTC),
        prediction_id=meta.get("prediction_id"),
        model_id=meta.get("model_id"),
        model_version=meta.get("model_version"),
        opened_at=sig.created_at,
        entry_price_cents=sig.price_cents,
        edge_cents=sig.edge_cents,
        regime_id=meta.get("regime_id"),
        cost_cents=cost,
        quantity=quantity,
    )


def test_two_phase_write_backfills_open_row():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    pid = ledger.record_prediction(sig, market_price_cents=46)

    ev = _settlement_for(sig, pnl=400, outcome=True)
    assert ledger.mark_settled(ev) is True

    row = db.rows[pid]
    assert row["settled_at"] is not None
    assert row["outcome"] is True
    assert row["gross_pnl_cents"] == 400
    assert row["realized_pnl_cents"] == 400  # cost unknown → gross carried
    assert row["cost_cents"] is None  # NULL = un-costed flag
    assert row["settled_price_cents"] == 100
    assert row["time_to_resolution_hours"] is not None
    # Only ONE row total — the join updated the open row, no duplicate insert.
    assert len(db.rows) == 1


def test_mark_settled_gross_vs_net_subtracts_known_cost():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    pid = ledger.record_prediction(sig)
    ev = _settlement_for(sig, pnl=400, cost=37)
    assert ledger.mark_settled(ev) is True
    row = db.rows[pid]
    assert row["gross_pnl_cents"] == 400
    assert row["cost_cents"] == 37
    assert row["realized_pnl_cents"] == 363  # net = gross - cost


def test_mark_settled_stamps_realized_value():
    # ADR-021 #52-weather (DECISION 1): an event carrying the true observed value
    # persists it onto the ledger row (read by the CRPS scorer); None for callers
    # that don't supply it.
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    pid = ledger.record_prediction(sig)
    ev = _settlement_for(sig, pnl=400)
    object.__setattr__(ev, "realized_value", 80.5)  # frozen dataclass
    assert ledger.mark_settled(ev) is True
    assert db.rows[pid]["realized_value"] == 80.5

    # A settlement without it leaves the column NULL (every non-weather domain).
    db2 = FakeDb()
    ledger2 = AlphaEventLedger(db=db2)
    sig2 = _stamped_signal()
    pid2 = ledger2.record_prediction(sig2)
    assert ledger2.mark_settled(_settlement_for(sig2, pnl=400)) is True
    assert db2.rows[pid2]["realized_value"] is None


def test_mark_settled_dedup_replayed_duplicate():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    ledger.record_prediction(sig)
    ev = _settlement_for(sig, pnl=400)

    assert ledger.mark_settled(ev) is True
    calls_after_first = db.execute_returning_calls
    # Identical settlement replayed (PgEventBus 24h replay / NOTIFY fan-out).
    assert ledger.mark_settled(ev) is False  # deduped on (contract_id, settled_at)
    # No further DB work on the duplicate — the seen-set short-circuits.
    assert db.execute_returning_calls == calls_after_first


def test_mark_settled_is_backtest_gate():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    ledger.record_prediction(sig)
    ev = _settlement_for(sig, pnl=400)
    assert ledger.mark_settled(ev, is_backtest=True) is False
    # The open row is untouched (no settlement back-filled).
    row = next(iter(db.rows.values()))
    assert row["settled_at"] is None
    assert db.execute_returning_calls == 0


def test_mark_settled_explicit_cost_overrides_event():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    pid = ledger.record_prediction(sig)
    ev = _settlement_for(sig, pnl=400, cost=10)
    assert ledger.mark_settled(ev, cost_cents=50) is True
    assert db.rows[pid]["realized_pnl_cents"] == 350  # 400 - 50 (explicit wins)


# ── Kalshi fee rule + the cost_cents producer ───────────────────────────────
#
# Audit 2026-08-01: ``cost_cents`` had NO producer anywhere, so every settled row
# carried NULL, ``realized_pnl_cents == gross_pnl_cents`` on ~1.1M rows, and the
# derived "realized = gross - cost" invariant was a tautology (its precondition
# never held). These pin the venue's ACTUAL fee rule — ``0.07·P·(1−P)`` rounded
# UP, once per order aggregate — and the fail-closed conditions under which the
# ledger will and will not derive a cost.


class TestKalshiFeeRule:
    """``kalshi_fee_cents`` — ceil, not round, and ceil ONCE on the aggregate.

    Source of the rule: ``docs/adr/027-satellite-mandate-alpha-over-preservation.md``
    ("Kalshi's fee is approximately ``0.07 × P × (1−P)``, **rounded up**", and again
    in the D1 experiment spec: "with Kalshi's ``0.07·P·(1−P)`` rounded up").
    ``KalshiCostModel.fee_cents`` uses ``round()`` per contract, which models a fee
    of EXACTLY ZERO at ≤7¢ and ≥93¢ — precisely the cheap-tail band ADR-027 says
    the schedule taxes hardest (10–20% of premium).
    """

    def test_cheap_tail_fee_is_one_cent_not_zero(self):
        # round(0.07 × 0.07 × 0.93 × 100) = round(0.4557) = 0 ← the defect.
        # ceil(0.4557) = 1 ← the venue.
        assert kalshi_fee_cents(7, 1) == 1
        assert kalshi_fee_cents(5, 1) == 1
        assert kalshi_fee_cents(1, 1) == 1

    def test_expensive_tail_is_symmetric(self):
        # P·(1−P) is symmetric about 50¢, so 93¢ costs the same as 7¢.
        assert kalshi_fee_cents(93, 1) == kalshi_fee_cents(7, 1) == 1
        assert kalshi_fee_cents(99, 1) == kalshi_fee_cents(1, 1) == 1

    def test_at_the_money_fee(self):
        # 0.07 × 0.5 × 0.5 × 100 = 1.75¢ → 2¢ (the maximum per contract).
        assert kalshi_fee_cents(50, 1) == 2

    def test_ceil_is_applied_once_on_the_order_aggregate(self):
        # 100 contracts at 7¢: the aggregate raw fee is 45.57¢ → 46¢.
        # Ceiling PER CONTRACT would charge 100¢ — a 2.2x over-charge.
        assert kalshi_fee_cents(7, 100) == 46
        # …and 10 at 50¢ is 17.5¢ → 18¢, not 10 × 2 = 20¢.
        assert kalshi_fee_cents(50, 10) == 18

    def test_no_fee_at_the_degenerate_boundaries(self):
        # A 0¢/100¢ contract has a zero variance term; a non-positive quantity is
        # not an order. Fail-closed to 0 rather than a negative or a raise.
        assert kalshi_fee_cents(0, 10) == 0
        assert kalshi_fee_cents(100, 10) == 0
        assert kalshi_fee_cents(50, 0) == 0
        assert kalshi_fee_cents(50, -3) == 0

    def test_exact_integer_arithmetic_never_over_ceils(self):
        # Computed as ceil(7·n·P·(100−P) / 10_000) in INTEGER arithmetic, so a
        # float artifact (2.0000000000000004 → 3) can never inflate a fee by a
        # cent. Both cases below divide EXACTLY, so a correct ceil adds nothing.
        assert kalshi_fee_cents(50, 2000) == 3500  # 7·2000·50·50 = 35_000_000
        assert kalshi_fee_cents(7, 10_000) == 4557  # 7·10_000·7·93 = 45_570_000

    def test_monotone_in_quantity(self):
        fees = [kalshi_fee_cents(37, n) for n in range(1, 40)]
        assert fees == sorted(fees)


class TestCostProducer:
    """``mark_settled`` derives ``cost_cents`` ONLY from measured inputs.

    Fail-closed by construction: without a quantity, a Kalshi-routed domain and a
    real 1–99¢ entry price there is no honest fee to compute, so the column stays
    NULL — the explicit "un-costed / gross" flag — rather than being filled with
    a guess.
    """

    def test_derives_entry_taker_fee_when_quantity_is_supplied(self):
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        ev = _settlement_for(sig, pnl=400)
        assert ledger.mark_settled(ev, quantity=10) is True
        row = db.rows[pid]
        assert row["cost_cents"] == 18  # ceil(0.07 × 10 × 0.5 × 0.5 × 100)
        assert row["gross_pnl_cents"] == 400
        assert row["realized_pnl_cents"] == 382  # net = gross - cost

    def test_cheap_tail_settle_is_charged_a_real_fee(self):
        # The ADR-027 case: a cheap-tail fill must not settle fee-free.
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=5)
        pid = ledger.record_prediction(sig)
        ev = _settlement_for(sig, pnl=95)
        assert ledger.mark_settled(ev, quantity=1) is True
        assert db.rows[pid]["cost_cents"] == 1
        assert db.rows[pid]["realized_pnl_cents"] == 94

    def test_derives_fee_from_event_quantity_attribute(self):
        # WS-3: THE production path. The bus subscriber calls
        # ``mark_settled(event, is_backtest=...)`` with no quantity kwarg, so the
        # fee only derives if the event itself carries the fill qty — this is the
        # round trip the SettlementEvent.quantity field exists to close.
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        ev = _settlement_for(sig, pnl=400, quantity=10)
        assert ledger.mark_settled(ev) is True
        row = db.rows[pid]
        assert row["cost_cents"] == 18  # ceil(0.07 × 10 × 0.5 × 0.5 × 100)
        assert row["realized_pnl_cents"] == 382

    def test_explicit_quantity_kwarg_beats_event_attribute(self):
        # Precedence pin: a measured/caller-supplied qty (1 → 2¢ at 50¢) must win
        # over the event's own attribute (10 → 18¢); values chosen to disagree so
        # a precedence swap reddens this test.
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        ev = _settlement_for(sig, pnl=98, quantity=10)
        assert ledger.mark_settled(ev, quantity=1) is True
        assert db.rows[pid]["cost_cents"] == 2
        assert db.rows[pid]["realized_pnl_cents"] == 96

    def test_forecast_settle_never_derives_a_fee_even_with_quantity(self):
        # A forecast settle had no position and paid no fee — the reason gate must
        # hold even if a future emitter mistakenly stamps a qty on a forecast event.
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        ev = _settlement_for(sig, pnl=0, quantity=10)
        assert ledger.mark_settled(ev, settle_reason="forecast") is True
        assert db.rows[pid]["cost_cents"] is None
        assert db.rows[pid]["realized_pnl_cents"] == 0

    def test_no_quantity_leaves_cost_null(self):
        # Today's SettlementEvent carries no quantity, so this is the LIVE path:
        # NULL, never a fabricated cost. Behaviour unchanged until the hook lands.
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        assert ledger.mark_settled(_settlement_for(sig, pnl=400)) is True
        assert db.rows[pid]["cost_cents"] is None
        assert db.rows[pid]["realized_pnl_cents"] == 400  # gross carried

    def test_non_kalshi_domain_leaves_cost_null(self):
        # Kalshi's schedule is not a general cost model — an equities/futures
        # settle must not be charged a prediction-market fee.
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(domain="equities", price_cents=50)
        pid = ledger.record_prediction(sig)
        assert ledger.mark_settled(_settlement_for(sig, pnl=400), quantity=10) is True
        assert db.rows[pid]["cost_cents"] is None

    def test_missing_or_degenerate_entry_price_leaves_cost_null(self):
        for bad_price in (None, 0, 100):
            db = FakeDb()
            ledger = AlphaEventLedger(db=db)
            sig = _stamped_signal(price_cents=50)
            pid = ledger.record_prediction(sig)
            ev = replace(_settlement_for(sig, pnl=400), entry_price_cents=bad_price)
            assert ledger.mark_settled(ev, quantity=10) is True
            assert db.rows[pid]["cost_cents"] is None, bad_price

    def test_forecast_settle_never_derives_a_cost(self):
        # A forecast/reconciler settle had no position, so no fee was charged.
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        ev = _settlement_for(sig, pnl=0)
        assert ledger.mark_settled(ev, quantity=10, settle_reason="forecast") is True
        assert db.rows[pid]["cost_cents"] is None

    def test_explicit_cost_wins_over_the_derivation(self):
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        ev = _settlement_for(sig, pnl=400)
        assert ledger.mark_settled(ev, cost_cents=99, quantity=10) is True
        assert db.rows[pid]["cost_cents"] == 99  # a measured TCA cost beats the model

    def test_event_carried_cost_wins_over_the_derivation(self):
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        ev = _settlement_for(sig, pnl=400, cost=7)
        assert ledger.mark_settled(ev, quantity=10) is True
        assert db.rows[pid]["cost_cents"] == 7

    def test_event_quantity_attribute_is_honoured_when_it_lands(self):
        """The remaining hook: a ``quantity`` on ``SettlementEvent``.

        ``SettlementEvent`` has no such field today (``settlement_bus.py`` is a
        frozen dataclass outside this module), so the derivation is inert on the
        live path. This pins that adding the field — plus one ``quantity=`` at the
        publish site — is all that is needed, with no further change here.
        """

        class _EventWithQuantity:
            def __init__(self, ev: SettlementEvent, quantity: int) -> None:
                self._ev = ev
                self.quantity = quantity

            def __getattr__(self, name: str) -> Any:
                return getattr(self._ev, name)

        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        ev = _EventWithQuantity(_settlement_for(sig, pnl=400), 10)
        assert ledger.mark_settled(ev) is True  # type: ignore[arg-type]
        assert db.rows[pid]["cost_cents"] == 18

    def test_historical_rows_are_never_back_filled(self):
        """Disclosure lock: a settled row is NEVER re-costed after the fact.

        Charging a computed fee onto a row that settled before a producer existed
        would fabricate a charge the venue never made. ``mark_settled``'s UPDATE is
        gated on ``settled_at IS NULL``, so a later replay carrying a quantity
        cannot retro-cost an already-settled, already-un-costed row.
        """
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        # Settle it the way production does today: no quantity → NULL cost.
        assert ledger.mark_settled(_settlement_for(sig, pnl=400)) is True
        assert db.rows[pid]["cost_cents"] is None
        # A later replay that DOES carry a quantity must not rewrite the row.
        ledger2 = AlphaEventLedger(db=db)  # fresh seen-set (post-restart)
        later = replace(_settlement_for(sig, pnl=400), settled_at=datetime.now(UTC))
        assert ledger2.mark_settled(later, quantity=10) is False
        assert db.rows[pid]["cost_cents"] is None
        assert db.rows[pid]["realized_pnl_cents"] == 400

    def test_forecast_settled_row_upgraded_by_a_real_settle_gets_costed(self):
        # The documented forecast→executed upgrade path: the sweep zeroes the row
        # first, then a genuine position settle lands. That IS a real trade, so it
        # carries a real fee.
        db = FakeDb()
        ledger = AlphaEventLedger(db=db)
        sig = _stamped_signal(price_cents=50)
        pid = ledger.record_prediction(sig)
        assert ledger.mark_settled(_settlement_for(sig, pnl=0), settle_reason="forecast")
        assert db.rows[pid]["cost_cents"] is None
        ledger2 = AlphaEventLedger(db=db)
        real = replace(_settlement_for(sig, pnl=400), settled_at=datetime.now(UTC))
        assert ledger2.mark_settled(real, quantity=10) is True
        assert db.rows[pid]["cost_cents"] == 18
        assert db.rows[pid]["realized_pnl_cents"] == 382


def test_mark_settled_unmatched_settlement_is_counted_not_inserted():
    # Panel review: a settlement with NO open prediction row must NOT be inserted
    # as a phantom (a fabricated predicted_at can never match a future real
    # prediction's natural key → corrupts the IC numerator). It is counted +
    # logged instead, and mark_settled returns False.
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    ev = _settlement_for(sig, pnl=250)  # no record_prediction → no open row
    assert ledger.mark_settled(ev) is False
    assert len(db.rows) == 0  # no phantom row inserted
    assert ledger.unmatched_settlements == 1


def _identityless(ev: SettlementEvent, **keep: Any) -> SettlementEvent:
    """The event with every identity field cleared except those in ``keep``."""
    cleared = {"prediction_id": None, "model_id": None, "model_version": None}
    cleared.update(keep)
    return replace(ev, **cleared)


def test_a_settlement_with_no_identity_is_counted_as_by_design_not_as_a_miss(caplog):
    """#2357: a book with no ledger identity (the weather-ensemble book) settles with no
    prediction_id and no model_id. There is no row it could match: counted apart, at
    INFO, and NOT in `unmatched_settlements`, the scoreboard's genuine-miss signal."""
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    ev = _identityless(_settlement_for(_stamped_signal(), pnl=250))
    with caplog.at_level("DEBUG", logger="sibyl.learning.alpha_event_ledger"):
        assert ledger.mark_settled(ev) is False
    assert ledger.unmatched_no_identity == 1
    assert ledger.unmatched_settlements == 0
    assert len(db.rows) == 0
    (rec,) = [r for r in caplog.records if "no ledger identity" in r.getMessage()]
    assert rec.levelname == "INFO"
    # The distinctive words, not only the substring used to find the record.
    assert "(no prediction_id, no model_id); not matched, by design" in rec.getMessage()
    assert rec.getMessage().endswith("no_identity=1")
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.parametrize(
    "keep",
    [
        pytest.param({"model_id": "nfl_v3"}, id="model_id-only"),
        pytest.param({"prediction_id": "p-lost"}, id="prediction_id-only"),
    ],
)
def test_control_a_settlement_with_any_identity_is_still_a_genuine_miss(caplog, keep):
    """Either identity field alone means the book HAS an identity it failed to match
    (a lost registry, a closed row): a WARNING, counted in `unmatched_settlements`."""
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    ev = _identityless(_settlement_for(_stamped_signal(), pnl=250), **keep)
    with caplog.at_level("DEBUG", logger="sibyl.learning.alpha_event_ledger"):
        assert ledger.mark_settled(ev) is False
    assert ledger.unmatched_settlements == 1
    assert ledger.unmatched_no_identity == 0
    assert [r for r in caplog.records if r.levelname == "WARNING" and "UNMATCHED" in r.getMessage()]


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"prediction_id": "", "model_id": ""}, id="empty-strings"),
        pytest.param({"model_version": 3}, id="a-version-alone"),
    ],
)
def test_no_identity_means_no_prediction_id_and_no_model_id_whatever_else(fields):
    """The condition is exactly `not prediction_id and not model_id`: empty strings are no
    identity (an `is None` test would miss them), and a model_version alone does not make
    one (nothing can be matched on a version)."""
    ledger = AlphaEventLedger(db=FakeDb())
    ev = _identityless(_settlement_for(_stamped_signal(), pnl=250), **fields)
    assert ledger.mark_settled(ev) is False
    assert ledger.unmatched_no_identity == 1
    assert ledger.unmatched_settlements == 0


def test_the_no_identity_counter_counts_each_settlement():
    ledger = AlphaEventLedger(db=FakeDb())
    base = _identityless(_settlement_for(_stamped_signal(), pnl=250))
    for i in range(3):
        # A different settle instant per event, so the replay dedup does not drop them.
        ev = replace(base, settled_at=datetime(2026, 9, 26, 12, i, tzinfo=UTC))
        assert ledger.mark_settled(ev) is False
    assert ledger.unmatched_no_identity == 3


def test_unmatched_settlement_never_inserts_even_across_restart():
    # A fresh ledger (empty seen-set, e.g. after a restart) still refuses to
    # insert a phantom for an unmatched settlement — the canonical ledger holds
    # only real prediction→settlement joins.
    db = FakeDb()
    ev = _settlement_for(_stamped_signal(), pnl=250)
    assert AlphaEventLedger(db=db).mark_settled(ev) is False
    assert AlphaEventLedger(db=db).mark_settled(ev) is False  # fresh ledger, same db
    assert len(db.rows) == 0


# ── lookup_open_identity: crash-durable identity recovery (task #51) ────────


def test_lookup_open_identity_returns_open_row_identity():
    # The ungraceful-restart recovery: with the in-memory registry gone, the
    # durable PG open row still carries the identity to recover.
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    pid = ledger.record_prediction(sig)

    recovered = ledger.lookup_open_identity(sig.contract_id, model_id="nfl_v3")
    assert recovered is not None
    assert recovered["prediction_id"] == pid
    assert recovered["model_id"] == "nfl_v3"
    assert recovered["model_version"] == 3
    assert recovered["regime_id"] == "1"


def test_lookup_open_identity_none_after_settled():
    # Once the row is settled it is no longer "open" → no identity to recover
    # (we recover only the in-flight prediction that lost its registry entry).
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    ledger.record_prediction(sig)
    assert ledger.mark_settled(_settlement_for(sig, pnl=400)) is True
    assert ledger.lookup_open_identity(sig.contract_id, model_id="nfl_v3") is None


def test_lookup_open_identity_none_when_no_row():
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    assert ledger.lookup_open_identity("KXNFLGAME-26-NOPE", model_id="nfl_v3") is None


def test_lookup_open_identity_never_returns_another_models_row():
    """#2357: ONE book's open row (model nfl_v3) on a contract. A caller asking under
    another model id gets nothing; only the row's own model recovers it. On gmk the
    ensemble book, which minted no identity, recovered "the newest open row of any
    model" (paper-weather's) and wrote its own P&L onto it (26 rows). The lookup is
    scoped to the caller."""
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()
    ledger.record_prediction(sig)
    assert ledger.lookup_open_identity(sig.contract_id, model_id="weather_ensemble") is None
    assert ledger.lookup_open_identity(sig.contract_id, model_id="nfl_v3") is not None


def test_lookup_open_identity_requires_the_callers_model():
    """No default: "any model" is exactly the borrowing path, so omitting the scope is
    a TypeError, and an empty scope recovers nothing without asking the database."""
    import inspect

    param = inspect.signature(AlphaEventLedger.lookup_open_identity).parameters["model_id"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty

    class _CountingDb:
        # Records, never raises: the lookup's own fail-soft `except` would swallow a
        # raise here and the test would pass whether or not it queried.
        def __init__(self) -> None:
            self.queries: list[str] = []

        def fetch_all_dicts(self, query, params=None):
            self.queries.append(query)
            return []

    db = _CountingDb()
    ledger = AlphaEventLedger(db=db)  # type: ignore[arg-type]
    assert ledger.lookup_open_identity("KXHIGHDEN-26SEP23-B80.5", model_id="") is None
    assert db.queries == []


@pytest.mark.parametrize(
    "error",
    [RuntimeError("PG down"), ValueError("bad row"), Exception("anything")],
    ids=["RuntimeError", "ValueError", "Exception"],
)
def test_lookup_open_identity_fail_soft_on_db_error(error):
    # Fail-soft: ANY DB error → None (never raises into the settle path), not only a
    # RuntimeError.
    class _RaisingDb:
        def execute(self, query, params=None):  # pragma: no cover - unused
            raise AssertionError

        def execute_returning(self, query, params=None):  # pragma: no cover - unused
            raise AssertionError

        def fetch_all_dicts(self, query, params=None):
            raise error

    ledger = AlphaEventLedger(db=_RaisingDb())
    assert ledger.lookup_open_identity("KXNFLGAME-26-KC", model_id="nfl_v3") is None


# ── SettlementEvent round-trip (the field-strip trap) ──────────────────────


def test_settlement_event_pg_roundtrip_preserves_all_provenance():
    from sibyl.learning.pg_event_bus import (
        _deserialize_settlement,
        _serialize_settlement,
    )

    opened = datetime(2026, 6, 28, 12, 0, tzinfo=UTC)
    settled = datetime(2026, 6, 28, 18, 30, tzinfo=UTC)
    ev = SettlementEvent(
        contract_id="KXNFLGAME-26-KC",
        predicted_prob=0.62,
        outcome=True,
        realized_pnl_cents=400,
        side="yes",
        domain="nfl",
        settled_at=settled,
        trace_id="abc123def456",
        side_known=True,
        strike_type="greater",
        floor_strike=1.5,
        cap_strike=None,
        prediction_id="pid_xyz",
        model_id="nfl_v3",
        model_version=3,
        opened_at=opened,
        entry_price_cents=54,
        edge_cents=8,
        regime_id="2",
        cost_cents=37,
        realized_value=81.4,
    )
    out = _deserialize_settlement(_serialize_settlement(ev))
    for f in (
        "prediction_id",
        "model_id",
        "model_version",
        "entry_price_cents",
        "edge_cents",
        "regime_id",
        "cost_cents",
        "strike_type",
        "trace_id",
        "realized_value",  # ADR-021 #52-weather (DECISION 1) — same round-trip trap
    ):
        assert getattr(out, f) == getattr(ev, f), f"field {f} stripped in PG round-trip"
    assert out.opened_at == opened  # datetime survives isoformat round-trip


def test_settlement_event_jsonl_replay_preserves_provenance(tmp_path):
    # The asdict()→json.dumps() persist path: opened_at is a datetime like
    # settled_at and must isoformat or the whole retry queue fails to persist.
    path = tmp_path / "retry.jsonl"
    bus = SettlementBus(persistence_path=path)

    class _Failing:
        def on_settlement(self, event: SettlementEvent) -> None:
            raise RuntimeError("boom")  # forces enqueue + persist

    bus.subscribe(_Failing())
    opened = datetime(2026, 6, 28, 12, 0, tzinfo=UTC)
    ev = SettlementEvent(
        contract_id="KXNFLGAME-26-KC",
        predicted_prob=0.62,
        outcome=True,
        realized_pnl_cents=400,
        side="yes",
        domain="nfl",
        settled_at=datetime(2026, 6, 28, 18, 30, tzinfo=UTC),
        prediction_id="pid_xyz",
        model_id="nfl_v3",
        model_version=3,
        opened_at=opened,
        edge_cents=8,
        regime_id="2",
        cost_cents=37,
        realized_value=81.4,
    )
    bus.publish(ev)  # subscriber raises → event persisted to JSONL
    assert path.exists()

    bus2 = SettlementBus(persistence_path=path)
    replayed = bus2.replay_events()
    assert len(replayed) == 1
    r = replayed[0]
    assert r.prediction_id == "pid_xyz"
    assert r.model_id == "nfl_v3"
    assert r.model_version == 3
    assert r.opened_at == opened
    assert r.edge_cents == 8
    assert r.regime_id == "2"
    assert r.cost_cents == 37
    assert r.realized_value == 81.4  # ADR-021 #52-weather — survives the asdict replay


# ── Real-PG integration (devdb) ────────────────────────────────────────────


@pytest.mark.integration
def test_two_phase_against_real_pg():
    """End-to-end against devdb: record an open row then settle it.

    Uses an existing registered model_id so the FK is satisfied. Cleans up the
    row it writes. Skips if PG / a usable model_id is unavailable.
    """
    from sibyl.db import get_db

    db = get_db()
    try:
        row = db.fetch_one_dict(
            "SELECT model_id, version FROM model_registry "
            "WHERE domain = 'nfl' ORDER BY version DESC LIMIT 1"
        )
    except Exception as exc:  # pragma: no cover - env dependent
        pytest.skip(f"devdb unavailable: {exc}")
    if not row:
        pytest.skip("no nfl model in model_registry to satisfy the FK")

    model_id = row["model_id"]
    version = int(row["version"])
    ledger = AlphaEventLedger(db=db)
    sig = _make_signal(contract_id="KXNFLTEST-INTEG-XYZ", metadata={})
    mint_signal_provenance(sig, model_id=model_id, model_version=version, regime_id="1")
    pid = sig.metadata["prediction_id"]
    try:
        assert ledger.record_prediction(sig, market_price_cents=46) == pid
        opened = sig.created_at
        ev = SettlementEvent(
            contract_id=sig.contract_id,
            predicted_prob=sig.model_prob,
            outcome=True,
            realized_pnl_cents=400,
            side=sig.side.value,
            domain="nfl",
            settled_at=datetime.now(UTC),
            prediction_id=pid,
            model_id=model_id,
            model_version=version,
            opened_at=opened,
            cost_cents=37,
        )
        assert ledger.mark_settled(ev) is True
        out = db.fetch_one_dict(
            "SELECT outcome, gross_pnl_cents, cost_cents, realized_pnl_cents, "
            "settled_at, time_to_resolution_hours FROM alpha_event_ledger "
            "WHERE prediction_id = %s",
            (pid,),
        )
        assert out is not None
        assert out["outcome"] is True
        assert out["gross_pnl_cents"] == 400
        assert out["cost_cents"] == 37
        assert out["realized_pnl_cents"] == 363
        assert out["settled_at"] is not None
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE prediction_id = %s", (pid,))


@pytest.mark.integration
def test_real_pg_natural_key_idempotent():
    """The DB UNIQUE backstop: a second insert on the natural key is a no-op."""
    from sibyl.db import get_db

    db = get_db()
    try:
        row = db.fetch_one_dict(
            "SELECT model_id, version FROM model_registry "
            "WHERE domain = 'nfl' ORDER BY version DESC LIMIT 1"
        )
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"devdb unavailable: {exc}")
    if not row:
        pytest.skip("no nfl model in model_registry")

    model_id, version = row["model_id"], int(row["version"])
    ledger = AlphaEventLedger(db=db)
    created = datetime.now(UTC)
    pids = []
    try:
        for _ in range(2):
            sig = _make_signal(contract_id="KXNFLTEST-IDEMPO-XYZ", metadata={})
            sig.created_at = created  # identical natural key
            mint_signal_provenance(sig, model_id=model_id, model_version=version)
            pids.append(sig.metadata["prediction_id"])
            ledger.record_prediction(sig)
        n = db.fetch_one_dict(
            "SELECT count(*) AS n FROM alpha_event_ledger "
            "WHERE contract_id = 'KXNFLTEST-IDEMPO-XYZ'"
        )
        assert n["n"] == 1  # ON CONFLICT DO NOTHING held
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE contract_id = 'KXNFLTEST-IDEMPO-XYZ'")


@pytest.mark.integration
def test_real_pg_record_only_true_writes_true():
    """P1b: record_prediction(record_only=True) persists TRUE on the real column."""
    from sibyl.db import get_db

    db = get_db()
    try:
        row = db.fetch_one_dict(
            "SELECT model_id, version FROM model_registry "
            "WHERE domain = 'nfl' ORDER BY version DESC LIMIT 1"
        )
    except Exception as exc:  # pragma: no cover - env dependent
        pytest.skip(f"devdb unavailable: {exc}")
    if not row:
        pytest.skip("no nfl model in model_registry to satisfy the FK")

    model_id, version = row["model_id"], int(row["version"])
    ledger = AlphaEventLedger(db=db)
    sig = _make_signal(contract_id="KXNFLTEST-RECORDONLY-TRUE", metadata={})
    mint_signal_provenance(sig, model_id=model_id, model_version=version)
    pid = sig.metadata["prediction_id"]
    try:
        assert ledger.record_prediction(sig, record_only=True) == pid
        out = db.fetch_one_dict(
            "SELECT record_only FROM alpha_event_ledger WHERE prediction_id = %s", (pid,)
        )
        assert out is not None
        assert out["record_only"] is True
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE prediction_id = %s", (pid,))


@pytest.mark.integration
def test_real_pg_record_only_defaults_false():
    """P1b: an ordinary (traded) record_prediction call writes record_only=FALSE."""
    from sibyl.db import get_db

    db = get_db()
    try:
        row = db.fetch_one_dict(
            "SELECT model_id, version FROM model_registry "
            "WHERE domain = 'nfl' ORDER BY version DESC LIMIT 1"
        )
    except Exception as exc:  # pragma: no cover - env dependent
        pytest.skip(f"devdb unavailable: {exc}")
    if not row:
        pytest.skip("no nfl model in model_registry to satisfy the FK")

    model_id, version = row["model_id"], int(row["version"])
    ledger = AlphaEventLedger(db=db)
    sig = _make_signal(contract_id="KXNFLTEST-RECORDONLY-FALSE", metadata={})
    mint_signal_provenance(sig, model_id=model_id, model_version=version)
    pid = sig.metadata["prediction_id"]
    try:
        assert ledger.record_prediction(sig) == pid
        out = db.fetch_one_dict(
            "SELECT record_only FROM alpha_event_ledger WHERE prediction_id = %s", (pid,)
        )
        assert out is not None
        assert out["record_only"] is False
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE prediction_id = %s", (pid,))


def test_open_forecast_contracts_earliest_per_contract():
    # ADR-021 #52-weather: the forecast-settlement sweep needs ONE row per open contract
    # — the EARLIEST predicted_at (the scoreboard dedups to that), even when a contract
    # was re-scanned/re-recorded (multiple open rows).
    from datetime import UTC, datetime

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    t_early = datetime(2026, 6, 29, 10, 0, tzinfo=UTC)
    t_late = datetime(2026, 6, 29, 10, 5, tzinfo=UTC)

    class _DB:
        def fetch_all_dicts(self, query, params=None):
            # the query targets open, non-backtest rows ordered ASC by predicted_at
            assert "settled_at IS NULL" in query and "ORDER BY predicted_at ASC" in query
            assert params == ("weather_v2", 1, "weather")
            return [
                {
                    "contract_id": "KXHIGHNY-26JUN29-T79",
                    "prediction_id": "p_early",
                    "model_id": "weather_v2",
                    "model_version": 1,
                    "regime_id": "1",
                    "predicted_at": t_early,
                    "predicted_prob": 0.7,
                },
                {
                    "contract_id": "KXHIGHNY-26JUN29-T79",
                    "prediction_id": "p_late",
                    "model_id": "weather_v2",
                    "model_version": 1,
                    "regime_id": "1",
                    "predicted_at": t_late,
                    "predicted_prob": 0.6,
                },
                {
                    "contract_id": "KXHIGHNY-26JUN29-T83",
                    "prediction_id": "p_other",
                    "model_id": "weather_v2",
                    "model_version": 1,
                    "regime_id": "1",
                    "predicted_at": t_early,
                    "predicted_prob": 0.2,
                },
            ]

    rows = AlphaEventLedger(db=_DB()).open_forecast_contracts("weather_v2", 1, "weather")
    by_cid = {r["contract_id"]: r for r in rows}
    assert len(rows) == 2  # collapsed to one per contract
    assert by_cid["KXHIGHNY-26JUN29-T79"]["prediction_id"] == "p_early"  # earliest wins
    assert by_cid["KXHIGHNY-26JUN29-T83"]["prediction_id"] == "p_other"


def test_open_forecast_contracts_fail_soft_on_no_db():
    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    led = AlphaEventLedger(db=None)
    assert led.open_forecast_contracts("weather_v2", 1, "weather") == []


def test_open_forecast_rows_for_domain_dedups_per_identity():
    # The ledger-driven sweep source (panel-approved re-key, 2026-07-01): ALL models'
    # open rows for a domain, ONE per (contract, model, version) — earliest
    # predicted_at wins — and the SQL itself excludes empty identity (unattributable
    # measurement noise) and bounds a backlog spike (LIMIT).
    from datetime import UTC, datetime

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    t_early = datetime(2026, 6, 29, 10, 0, tzinfo=UTC)
    t_late = datetime(2026, 6, 29, 10, 5, tzinfo=UTC)

    def _row(cid, model, version, pid, t):
        return {
            "contract_id": cid,
            "prediction_id": pid,
            "model_id": model,
            "model_version": version,
            "regime_id": "1",
            "predicted_at": t,
            "predicted_prob": 0.5,
        }

    class _DB:
        def fetch_all_dicts(self, query, params=None):
            assert "WHERE domain = %s" in query
            assert "settled_at IS NULL" in query
            assert "model_id <> ''" in query and "model_version IS NOT NULL" in query
            assert "ORDER BY predicted_at ASC" in query and "LIMIT %s" in query
            # Head-of-line fix (2026-07-02): the identity dedup is pushed DOWN to
            # SQL so LIMIT bounds identities, not raw rows — ancient unresolvable
            # rows can no longer pin the window (3.7k legacy economics rows).
            assert "DISTINCT ON (contract_id, model_id, model_version)" in query
            assert "ORDER BY contract_id, model_id, model_version, predicted_at ASC" in query
            assert params == ("weather", 500)
            return [
                # same (contract, model, version) twice → earliest wins
                _row("KXHIGHDEN-26JUN30-T89", "weather_v2", 2, "p_early", t_early),
                _row("KXHIGHDEN-26JUN30-T89", "weather_v2", 2, "p_late", t_late),
                # same contract, DIFFERENT model → its own entry (cohort identity)
                _row("KXHIGHDEN-26JUN30-T89", "weather_v3_challenger", 3, "p_ch", t_early),
            ]

    rows = AlphaEventLedger(db=_DB()).open_forecast_rows_for_domain("weather")
    by_key = {(r["model_id"], r["model_version"]): r for r in rows}
    assert len(rows) == 2  # collapsed per (contract, model, version)
    assert by_key[("weather_v2", 2)]["prediction_id"] == "p_early"  # earliest wins
    assert by_key[("weather_v3_challenger", 3)]["prediction_id"] == "p_ch"


def test_open_forecast_rows_for_domain_fail_soft_on_no_db():
    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    led = AlphaEventLedger(db=None)
    assert led.open_forecast_rows_for_domain("weather") == []


class _PagingFakeDb:
    """Emulates the REAL Postgres shape of ``_OPEN_FORECAST_DOMAIN_SELECT`` /
    ``_OPEN_FORECAST_DOMAIN_SELECT_PAGE`` (DISTINCT ON dedup + cursor pagination) over
    an in-memory row list, so the pagination test below exercises the actual
    two-query pagination CONTRACT (routing on query text, cursor semantics) rather
    than a naive fake that would paper over a non-paginating implementation by
    returning everything on one call regardless of ``LIMIT``.
    """

    _COLS = (
        "contract_id",
        "prediction_id",
        "model_id",
        "model_version",
        "regime_id",
        "predicted_at",
        "predicted_prob",
        "event_ticker",
    )

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def _deduped(self, domain: str) -> list[dict[str, Any]]:
        open_rows = [
            r
            for r in self._rows
            if r["domain"] == domain
            and r["settled_at"] is None
            and not r["is_backtest"]
            and r["model_id"]
            and r["model_version"] is not None
        ]
        # DISTINCT ON (contract_id, model_id, model_version) ORDER BY ..., predicted_at
        # ASC → earliest predicted_at wins per identity (mirrors the inner subquery).
        by_identity: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
        for r in sorted(
            open_rows,
            key=lambda r: (r["contract_id"], r["model_id"], r["model_version"], r["predicted_at"]),
        ):
            key = (r["contract_id"], r["model_id"], r["model_version"])
            by_identity.setdefault(key, r)
        return sorted(by_identity.values(), key=lambda r: (r["predicted_at"], r["prediction_id"]))

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        params = params or ()
        q = query.strip()
        assert "DISTINCT ON (contract_id, model_id, model_version)" in q
        if "WHERE (predicted_at, prediction_id) > (%s, %s)" in q:
            domain, cur_at, cur_pid, limit = params
            rows = [
                r
                for r in self._deduped(domain)
                if (r["predicted_at"], r["prediction_id"]) > (cur_at, cur_pid)
            ]
        else:
            domain, limit = params
            rows = self._deduped(domain)
        return [{c: r[c] for c in self._COLS} for r in rows[:limit]]


def test_open_forecast_rows_for_domain_paginates_past_a_single_page():
    # P1b (task #4): one crypto event can record up to ~188 brackets. With
    # N_concurrent_events x 2 identities (production + shadow) the open-row count
    # routinely exceeds a single fixed-LIMIT page — a single un-paginated SELECT
    # silently drops every identity past the page boundary, and a dropped bracket
    # means its event's scalar-bracket partition never completes (the scorer drops
    # the whole event). Seeds 12 distinct (contract_id, model_id, model_version)
    # identities — 2 events x 2 identities x 3 brackets each — and forces a small
    # page size (limit=5, well under 12) so a correct implementation MUST issue
    # multiple pages to return them all.
    from datetime import UTC, datetime, timedelta

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    base = datetime(2026, 7, 14, 12, 0, tzinfo=UTC)
    seeded: list[dict[str, Any]] = []
    i = 0
    for event in ("KXBTC-26JUL1412", "KXETH-26JUL1412"):
        for model_id, model_version in (("crypto_v16b", 1), ("crypto_v17_shadow", 2)):
            for bracket in range(3):
                seeded.append(
                    {
                        "domain": "crypto",
                        "contract_id": f"{event}-B{bracket}",
                        "prediction_id": f"pid_{i}",
                        "model_id": model_id,
                        "model_version": model_version,
                        "regime_id": None,
                        "predicted_at": base + timedelta(seconds=i),
                        "predicted_prob": 0.1,
                        "event_ticker": event,
                        "settled_at": None,
                        "is_backtest": False,
                    }
                )
                i += 1
    assert len(seeded) == 12  # > the forced page size (5) below

    db = _PagingFakeDb(seeded)
    rows = AlphaEventLedger(db=db).open_forecast_rows_for_domain("crypto", limit=5)

    assert len(rows) == 12  # every seeded identity — not a truncated 5-row page
    assert {r["prediction_id"] for r in rows} == {r["prediction_id"] for r in seeded}
    assert len({r["prediction_id"] for r in rows}) == 12  # no duplicates from pagination


def test_open_forecast_rows_for_domain_single_short_page_makes_one_call():
    # The common case (backlog fits in one page) must not issue a spurious second
    # round-trip: a short first page (< limit) should terminate the loop immediately.
    from datetime import UTC, datetime

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    t = datetime(2026, 7, 14, 12, 0, tzinfo=UTC)
    seeded = [
        {
            "domain": "crypto",
            "contract_id": f"KXBTC-26JUL1412-B{i}",
            "prediction_id": f"pid_{i}",
            "model_id": "crypto_v16b",
            "model_version": 1,
            "regime_id": None,
            "predicted_at": t,
            "predicted_prob": 0.1,
            "event_ticker": "KXBTC-26JUL1412",
            "settled_at": None,
            "is_backtest": False,
        }
        for i in range(3)
    ]

    class _CountingPagingFakeDb(_PagingFakeDb):
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            super().__init__(rows)
            self.calls = 0

        def fetch_all_dicts(self, query, params=None):
            self.calls += 1
            return super().fetch_all_dicts(query, params)

    db = _CountingPagingFakeDb(seeded)
    rows = AlphaEventLedger(db=db).open_forecast_rows_for_domain("crypto", limit=500)
    assert len(rows) == 3
    assert db.calls == 1


def test_open_forecast_rows_for_domain_tiebreak_across_page_boundary():
    # Regression for the pagination cursor's SECOND key (prediction_id). The cursor is
    # keyset ``(predicted_at, prediction_id)``, not predicted_at alone — because a group
    # of rows sharing ONE predicted_at can STRADDLE a page boundary. A predicted_at-only
    # cursor would either SKIP the same-timestamp rows after the boundary (WHERE
    # predicted_at > cursor_at drops the ties) or DUPLICATE the boundary row (WHERE >=).
    # This seeds a 3-row tie group (all sharing predicted_at T, distinct prediction_ids,
    # distinct identities) positioned at rows N-1/N/N+1 for page size N=4, so the
    # page-1/page-2 split falls in the MIDDLE of the tie group, then asserts every row is
    # returned EXACTLY once.
    from datetime import UTC, datetime, timedelta

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    base = datetime(2026, 7, 14, 12, 0, tzinfo=UTC)
    tie_at = base + timedelta(seconds=3)  # the shared predicted_at of the straddle group
    # Row i's predicted_at: 0,1,2 distinct+early; 3,4,5 all == tie_at (the tie group);
    # 6 later. With page size 4 the boundary falls between idx 3 and idx 4 — i.e. inside
    # the tie group. prediction_ids are zero-padded so their string order (pid_03 <
    # pid_04 < pid_05) is deterministic, matching the outer ORDER BY tie-break.
    times = [
        base,
        base + timedelta(seconds=1),
        base + timedelta(seconds=2),
        tie_at,
        tie_at,
        tie_at,
        base + timedelta(seconds=4),
    ]
    seeded = [
        {
            "domain": "crypto",
            "contract_id": f"KXBTC-26JUL1412-B{i}",  # distinct identity per row → no dedup collapse
            "prediction_id": f"pid_{i:02d}",
            "model_id": "crypto_v16b",
            "model_version": 1,
            "regime_id": None,
            "predicted_at": times[i],
            "predicted_prob": 0.1,
            "event_ticker": "KXBTC-26JUL1412",
            "settled_at": None,
            "is_backtest": False,
        }
        for i in range(7)
    ]
    # Sanity: the three tie rows share one predicted_at and straddle the page-4 boundary.
    assert sum(1 for r in seeded if r["predicted_at"] == tie_at) == 3

    class _CountingPagingFakeDb(_PagingFakeDb):
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            super().__init__(rows)
            self.calls = 0

        def fetch_all_dicts(self, query, params=None):
            self.calls += 1
            return super().fetch_all_dicts(query, params)

    db = _CountingPagingFakeDb(seeded)
    rows = AlphaEventLedger(db=db).open_forecast_rows_for_domain("crypto", limit=4)

    returned = [r["prediction_id"] for r in rows]
    assert len(returned) == 7  # every row (no tie-group row skipped)
    assert set(returned) == {r["prediction_id"] for r in seeded}
    assert len(set(returned)) == 7  # no boundary row duplicated
    # Exactly two pages: a full first page (4) then a short second page (3). An
    # under-advancing cursor would still (eventually) return the right rows but via more
    # pages — this pins the page count so that regression is caught (mirrors the
    # short-page test's db.calls assertion).
    assert db.calls == 2


def test_on_settlement_skips_crypto_single_settler():
    # P1b single-settler (2026-07-15, panel-unanimous): the bus path is the paper
    # book settling its traded positions; for crypto it back-filled paper PnL onto
    # record_only FORECAST rows seconds before the joint sweep, tripping the
    # fail-closed event_has_settled_bracket guard and stranding the other ~180
    # brackets open forever (observed live, KXBTC-26JUL1422). on_settlement must
    # SKIP crypto — the sweep (mark_settled_forecasts) is crypto's only settler.
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _make_signal(contract_id="KXBTC-26JUL1522-B64650", domain="crypto", metadata={})
    mint_signal_provenance(sig, model_id="crypto_v16b", model_version=16)
    pid = ledger.record_prediction(
        sig,
        event_ticker="KXBTC-26JUL1522",
        strike_type="between",
        floor_strike=64600.0,
        cap_strike=64699.99,
        record_only=True,
    )
    ev = _settlement_for(sig, pnl=-3222)
    ledger.on_settlement(ev)
    assert db.rows[pid]["settled_at"] is None  # row stays OPEN for the sweep
    assert db.rows[pid].get("realized_pnl_cents") is None  # no paper PnL on a forecast row
    # The guard lives ONLY at the bus entrypoint: a DIRECT settle call still lands
    # (proving mark_settled itself is un-gated). The sweep's real API —
    # mark_settled_forecasts — never routes through on_settlement at all
    # (structurally disjoint) and is pinned by its own dedicated test
    # (test_mark_settled_forecasts_settles_all_open_rows_for_contract); the
    # generic FakeDb here doesn't emulate its UPDATE, so we assert the guard
    # boundary with mark_settled directly.
    assert ledger.mark_settled(ev, settle_reason="forecast") is True
    assert db.rows[pid]["settle_reason"] == "forecast"


def test_on_settlement_non_crypto_still_settles():
    # Regression: the single-settler guard is crypto-ONLY — an nfl bus settlement
    # back-fills exactly as before (incl. the position-upgrade design at
    # test_position_settle_upgrades_forecast_settled_row).
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal()  # nfl_v3
    pid = ledger.record_prediction(sig)
    ledger.on_settlement(_settlement_for(sig, pnl=400))
    assert db.rows[pid]["settled_at"] is not None
    assert db.rows[pid]["realized_pnl_cents"] == 400


def test_position_settle_upgrades_forecast_settled_row():
    # Panel landmine (re-key review, 2026-07-01): the domain-scoped forecast sweep can
    # settle a contract another book holds as a POSITION (observe-only: pnl=0,
    # settle_reason='forecast') before that book's position settle lands. The position
    # settle must UPGRADE the row with real executed PnL — never be blocked by
    # first-writer-wins — while forecast-flavored events never overwrite anything.
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _make_signal(metadata={})
    mint_signal_provenance(sig, model_id="nfl_v3", model_version=3)
    ledger.record_prediction(sig)
    pid = sig.metadata["prediction_id"]

    def _event(pnl, hour):
        return SettlementEvent(
            contract_id=sig.contract_id,
            predicted_prob=0.62,
            outcome=True,
            realized_pnl_cents=pnl,
            side=Side.YES,
            domain="nfl",
            settled_at=datetime(2026, 6, 30, hour, 0, tzinfo=UTC),
            prediction_id=pid,
        )

    # 1) The forecast sweep settles first (observe-only).
    assert ledger.mark_settled(_event(0, 18), settle_reason="forecast") is True
    assert db.rows[pid]["settle_reason"] == "forecast"
    assert db.rows[pid]["realized_pnl_cents"] == 0

    # 2) The position settle UPGRADES the forecast-settled row with real PnL.
    assert ledger.mark_settled(_event(4400, 19), settle_reason="expiry") is True
    assert db.rows[pid]["settle_reason"] == "expiry"
    assert db.rows[pid]["realized_pnl_cents"] == 4400

    # 3) A later forecast-flavored event never re-touches the settled row.
    assert ledger.mark_settled(_event(0, 20), settle_reason="forecast") is False
    assert db.rows[pid]["settle_reason"] == "expiry"
    assert db.rows[pid]["realized_pnl_cents"] == 4400


@pytest.mark.parametrize("sweep_reason", ["venue_determination", "venue_determined_unfinalized"])
def test_position_settle_upgrades_a_row_the_weather_sweep_settled_from_the_venue(sweep_reason):
    # #2353: since #2313 the weather sweep settles as the VENUE's reason, not 'forecast'.
    # The clause admitted only 'forecast', so the executed P&L of a position settling
    # after that sweep matched no row and was dropped (7/7 ensemble settles on gmk since
    # 09-24). The SQL is pinned on a real database in test_upgrade_clause_pg.py.
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _make_signal(metadata={})
    mint_signal_provenance(sig, model_id="weather_v2", model_version=2)
    ledger.record_prediction(sig)
    pid = sig.metadata["prediction_id"]

    def _event(pnl, hour):
        return SettlementEvent(
            contract_id=sig.contract_id,
            predicted_prob=0.62,
            outcome=True,
            realized_pnl_cents=pnl,
            side=Side.YES,
            domain="weather",
            settled_at=datetime(2026, 9, 24, hour, 0, tzinfo=UTC),
            prediction_id=pid,
        )

    assert ledger.mark_settled(_event(0, 13), settle_reason=sweep_reason) is True
    assert ledger.mark_settled(_event(4400, 14), settle_reason="venue_determination") is True
    assert db.rows[pid]["realized_pnl_cents"] == 4400
    assert db.rows[pid]["settle_reason"] == "venue_determination"


def test_mark_settled_forecasts_settles_all_open_rows_for_contract():
    # ADR-021 #52-weather: a restart resets the in-memory record-once guard, so a contract
    # can hold MULTIPLE open rows. The direct back-fill settles EVERY open non-backtest row
    # for the contract (not one prediction_id) — no orphans — and is idempotent.
    from datetime import UTC, datetime

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    settled_at = datetime(2026, 6, 29, 18, 0, tzinfo=UTC)

    class _DB:
        def __init__(self):
            self.rows = [
                {"cid": "T79", "mid": "weather_v2", "mv": 1, "settled": None, "bt": False},
                {
                    "cid": "T79",
                    "mid": "weather_v2",
                    "mv": 1,
                    "settled": None,
                    "bt": False,
                },  # restart dup
                {
                    "cid": "T83",
                    "mid": "weather_v2",
                    "mv": 1,
                    "settled": None,
                    "bt": False,
                },  # other contract
                {
                    "cid": "T79",
                    "mid": "weather_v2",
                    "mv": 1,
                    "settled": "done",
                    "bt": False,
                },  # already settled
                {
                    "cid": "T79",
                    "mid": "weather_v2",
                    "mv": 1,
                    "settled": None,
                    "bt": True,
                },  # backtest
            ]

        def execute_returning(self, query, params=None):
            q = query.strip()
            assert q.startswith("WITH upd AS")
            assert "settled_at IS NULL" in q and "COALESCE(is_backtest" in q
            _outcome, _price, s_at, reason, rv, cid, mid, mv = params
            n = 0
            for r in self.rows:
                if (
                    r["cid"] == cid
                    and r["mid"] == mid
                    and r["mv"] == mv
                    and r["settled"] is None
                    and not r["bt"]
                ):
                    r["settled"] = s_at
                    r["reason"] = reason
                    r["rv"] = rv
                    n += 1
            return (n,)

    db = _DB()
    led = AlphaEventLedger(db=db)

    def _settle():
        return led.mark_settled_forecasts(
            contract_id="T79",
            model_id="weather_v2",
            model_version=1,
            outcome=True,
            realized_value=80.5,
            settled_at=settled_at,
        )

    assert _settle() == 2  # both open non-backtest T79 rows; settled + backtest untouched
    assert _settle() == 0  # idempotent — nothing left open
    # Default provenance stamp is the live settle sweep's 'forecast'.
    assert {r.get("reason") for r in db.rows if r.get("settled") == settled_at} == {"forecast"}

    # The M5 reconciler passes its own settle_reason — parameterized through.
    assert (
        led.mark_settled_forecasts(
            contract_id="T83",
            model_id="weather_v2",
            model_version=1,
            outcome=False,
            realized_value=None,
            settled_at=settled_at,
            settle_reason="reconciler_cache",
        )
        == 1
    )
    (t83,) = [r for r in db.rows if r["cid"] == "T83"]
    assert t83["reason"] == "reconciler_cache"


def test_mark_settled_forecasts_fail_soft():
    from datetime import UTC, datetime

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    s_at = datetime(2026, 6, 29, 18, 0, tzinfo=UTC)
    kw = dict(
        contract_id="T79", model_id="weather_v2", outcome=True, realized_value=1.0, settled_at=s_at
    )

    # no db → 0
    assert AlphaEventLedger(db=None).mark_settled_forecasts(model_version=1, **kw) == 0

    # model_version None → 0, and the db is never touched (no malformed UPDATE)
    class _Boom:
        def execute_returning(self, q, p=None):
            raise AssertionError("must not query when model_version is None")

    assert AlphaEventLedger(db=_Boom()).mark_settled_forecasts(model_version=None, **kw) == 0

    # raising db → 0 (fail-soft, swallowed)
    class _Raise:
        def execute_returning(self, q, p=None):
            raise RuntimeError("db down")

    assert AlphaEventLedger(db=_Raise()).mark_settled_forecasts(model_version=1, **kw) == 0


def test_event_has_settled_bracket_detects_and_fails_closed():
    # ADR-021 #44 reconciliation guard: True iff the event already has a settled
    # bracket; fail-CLOSED (True) on no-db / None-version / DB error so a verification
    # failure never lets the sweep settle a partial partition.
    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    kw = dict(event_ticker="KXETH-26JUN2901", model_id="crypto_v16b")

    class _DB:
        def __init__(self, hit):
            self._hit = hit

        def execute_returning(self, query, params=None):
            assert query.strip().startswith("SELECT 1 FROM alpha_event_ledger")
            assert "settled_at IS NOT NULL" in query
            return (1,) if self._hit else None

    assert (
        AlphaEventLedger(db=_DB(hit=True)).event_has_settled_bracket(model_version=1, **kw) is True
    )
    assert (
        AlphaEventLedger(db=_DB(hit=False)).event_has_settled_bracket(model_version=1, **kw)
        is False
    )
    # fail-closed (True) on bad input + DB error — same guard the db-None path hits.
    assert (
        AlphaEventLedger(db=_DB(hit=False)).event_has_settled_bracket(model_version=None, **kw)
        is True
    )

    class _Boom:
        def execute_returning(self, q, p=None):
            raise RuntimeError("db down")

    assert AlphaEventLedger(db=_Boom()).event_has_settled_bracket(model_version=1, **kw) is True


# ── ADR-021 #24 tripwire: side='no' fallback is never silent ────────────────


def _no_side_signal(*, metadata: dict[str, Any] | None = None, model_prob: float = 0.7) -> Signal:
    sig = Signal(
        contract_id="KXBTC-26JUN0508-B62000",
        side=Side.NO,
        quantity=1,
        price_cents=30,
        edge_cents=5,
        model_prob=model_prob,  # P(NO) — the bet-side confidence
        confidence=0.8,
        strategy="signal_ensemble",
        domain="crypto",
        metadata=metadata or {},
    )
    mint_signal_provenance(
        sig, model_id="crypto_v16b", model_version=1, model_dir=None, regime_id="1"
    )
    return sig


@pytest.fixture
def _reset_tripwire(monkeypatch):
    import sibyl.learning.alpha_event_ledger as ael

    monkeypatch.setattr(ael, "SIDE_RELATIVE_NO_FALLBACKS", 0)
    monkeypatch.setattr(ael, "_side_relative_warned_models", set())
    return ael


def test_no_side_fallback_warns_and_counts(caplog, _reset_tripwire):
    ael = _reset_tripwire
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    with caplog.at_level("WARNING", logger="sibyl.learning.alpha_event_ledger"):
        pid = ledger.record_prediction(_no_side_signal())
    assert pid is not None
    # Fallback behavior unchanged: the side-relative model_prob IS recorded…
    assert db.rows[pid]["predicted_prob"] == pytest.approx(0.7)
    # …but NEVER silently: counted + warned.
    assert ael.SIDE_RELATIVE_NO_FALLBACKS == 1
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any("forecast_prob" in r.getMessage() for r in warnings)


def test_no_side_fallback_warns_once_per_model_then_debug(caplog, _reset_tripwire):
    ael = _reset_tripwire
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    with caplog.at_level("DEBUG", logger="sibyl.learning.alpha_event_ledger"):
        sig1 = _no_side_signal()
        ledger.record_prediction(sig1)
        sig2 = _no_side_signal()
        sig2.contract_id = "KXBTC-26JUN0509-B63000"
        sig2.metadata["prediction_id"] = "fresh-2"  # new natural key
        ledger.record_prediction(sig2)
    tripwire = [r for r in caplog.records if "P(bet side), NOT P(YES)" in r.getMessage()]
    assert [r.levelname for r in tripwire] == ["WARNING", "DEBUG"]
    assert ael.SIDE_RELATIVE_NO_FALLBACKS == 2  # counter keeps counting


def test_no_side_with_forecast_prob_stamp_is_silent(caplog, _reset_tripwire):
    ael = _reset_tripwire
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    with caplog.at_level("DEBUG", logger="sibyl.learning.alpha_event_ledger"):
        pid = ledger.record_prediction(
            _no_side_signal(metadata={"forecast_prob": 0.3}, model_prob=0.7)
        )
    assert db.rows[pid]["predicted_prob"] == pytest.approx(0.3)  # the P(YES) forecast
    assert ael.SIDE_RELATIVE_NO_FALLBACKS == 0
    assert not [r for r in caplog.records if "P(bet side), NOT P(YES)" in r.getMessage()]


def test_yes_side_fallback_does_not_trip(caplog, _reset_tripwire):
    # For side='yes' the fallback records P(YES) anyway — no corruption, no noise.
    ael = _reset_tripwire
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    with caplog.at_level("DEBUG", logger="sibyl.learning.alpha_event_ledger"):
        pid = ledger.record_prediction(_stamped_signal(model_prob=0.62))
    assert db.rows[pid]["predicted_prob"] == pytest.approx(0.62)
    assert ael.SIDE_RELATIVE_NO_FALLBACKS == 0
    assert not [r for r in caplog.records if "P(bet side), NOT P(YES)" in r.getMessage()]


# ── the raw two-sided touch must reach its OWN columns (migration 061) ────────
#
# `market_price_cents` is the TRADED-SIDE price, so `canonical_market_p_yes_cents`
# recovers the ask from a YES row and the bid from a NO row — and the side is chosen
# by `model >= mid`. The canonical "market ladder" is therefore ask on the brackets
# the model likes and bid on the ones it doesn't: a benchmark that is a FUNCTION OF
# THE MODEL being benchmarked. Two identities of a paired comparison then get two
# different baselines, exactly where they disagree. These columns store the raw touch
# so a side-independent baseline is reconstructable.
#
# A mutation nulling the stored bid survived the caller-side tests: they proved the
# ladder PASSES the value, not that the ledger STORES it.


def test_record_prediction_stores_the_raw_two_sided_touch():
    from datetime import UTC, datetime

    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    seen = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
    pid = ledger.record_prediction(
        _stamped_signal(),
        market_price_cents=56,  # traded side (a NO entry: 100 - bid)
        quote_bid_cents=44,
        quote_ask_cents=48,
        quote_observed_at=seen,
    )
    row = db.rows[pid]
    assert row["quote_bid_cents"] == 44
    assert row["quote_ask_cents"] == 48
    assert row["quote_observed_at"] == seen
    # The traded-side column keeps its own meaning — it is the fill cost basis.
    assert row["market_price_cents"] == 56


def test_record_prediction_defaults_the_touch_columns_to_null():
    """Omitted = not observed. No derivation from market_price_cents: half a quote
    inferred from the other half is a fabrication with a plausible face."""
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    pid = ledger.record_prediction(_stamped_signal(), market_price_cents=46)
    row = db.rows[pid]
    assert row["quote_bid_cents"] is None
    assert row["quote_ask_cents"] is None
    assert row["quote_observed_at"] is None


def test_the_touch_columns_are_not_side_relative():
    """A YES row and a NO row over the SAME book store the SAME bid/ask.

    This is the property that makes the columns useful: `market_price_cents`
    differs between the two (it is the cost of the side taken), the raw touch
    does not.
    """
    from datetime import UTC, datetime

    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    seen = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
    bid, ask = 44, 48

    yes = ledger.record_prediction(
        _stamped_signal(contract_id="KXBTC-YES"),
        market_price_cents=ask,
        quote_bid_cents=bid,
        quote_ask_cents=ask,
        quote_observed_at=seen,
    )
    no = ledger.record_prediction(
        _stamped_signal(contract_id="KXBTC-NO"),
        market_price_cents=100 - bid,
        quote_bid_cents=bid,
        quote_ask_cents=ask,
        quote_observed_at=seen,
    )
    a, b = db.rows[yes], db.rows[no]
    assert a["market_price_cents"] != b["market_price_cents"]
    assert (a["quote_bid_cents"], a["quote_ask_cents"]) == (
        b["quote_bid_cents"],
        b["quote_ask_cents"],
    )


def test_an_unknown_flagged_row_surfaces_null_in_every_price_like_column():
    """The 50c sentinel on `Signal.price_cents` must not reach ANY price column.

    `Signal.price_cents` is a non-optional int, so a synthesized record-only row
    with no quote has to put SOMETHING there, and that something is
    `_UNKNOWN_PRICE_CENTS` (50). The split is coherent only while the ledger never
    falls back from `signal.price_cents` for a row that has DECLARED its quote
    unknown — and 50 is the maximally invisible fabrication to get wrong: it is
    self-complementary under `canonical_market_p_yes_cents` (100-50 == 50), sits
    dead-centre of the plausible range, and is literally the value 1.03M rows were
    quarantined for. If a path ever materializes it, it will not be visible by
    inspection. So pin it rather than reason about it.
    """
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal(price_cents=50, metadata={"forecast_prob": 0.62})
    sig.metadata[MARKET_PRICE_UNKNOWN_KEY] = True

    pid = ledger.record_prediction(sig, market_price_cents=None, record_only=True)
    row = db.rows[pid]

    price_like = [c for c in row if "price" in c or "quote" in c]
    assert price_like, "guard against this test silently checking nothing"
    for col in price_like:
        assert row[col] is None, f"{col} materialized the sentinel: {row[col]!r}"

    # edge_cents is the column the first pass MISSED. With no quote the ladder
    # computes `model_prob_cents - 50`, an edge against a fabricated market — a
    # plausible integer, in range, sitting one column over from the NULL everyone
    # was watching. "No edge computable" is the true statement here.
    assert row["edge_cents"] is None, (
        f"edge_cents carried an edge against the 50c sentinel: {row['edge_cents']!r}"
    )


def test_without_the_unknown_flag_the_ledger_still_falls_back_to_the_signal():
    """The complement, so the test above cannot pass by the fallback being dead.

    A caller that simply OMITS the quote (rather than declaring it unknown) keeps
    the historical convenience fallback — that behaviour is what the flag exists to
    suppress, and a test that only checks the suppressed case would stay green if
    the fallback were removed entirely.
    """
    db = FakeDb()
    ledger = AlphaEventLedger(db=db)
    sig = _stamped_signal(price_cents=47, metadata={"forecast_prob": 0.62})

    pid = ledger.record_prediction(sig, market_price_cents=None)
    assert db.rows[pid]["market_price_cents"] == 47
    # ... and a genuine edge is still recorded, so the NULL above is the FLAG's
    # doing rather than edge_cents having been broken outright.
    assert db.rows[pid]["edge_cents"] == sig.edge_cents
