"""ADR-027 measurement gap: the equities paper-decision slate ledger.

Equities — the canonical production strategy (v7 LambdaRank) — writes ZERO
``alpha_event_ledger`` rows today, so the one domain the whole campaign is
about is structurally unmeasurable on the mandated edge-vs-market metric.
``sibyl.execution.equities_slate_ledger`` closes that: it records the daily
ranked slate as one ledger row per name, market-relative from the start, so
forward returns can be back-filled later from the price store.

These tests pin the four load-bearing behaviours the writer exists for:

* identity — N names produce N rows carrying the (model_id, model_version)
  that ranked them, the slate cross-section key, and the 1-based rank;
* honesty — a ranker has no probability and no cents-edge, so those columns
  are NaN / NULL rather than a fabricated 0.5 / 0;
* market-relativity — a decision-time price is recorded only when it is
  genuinely a decision-time observation, else the row is marked UNKNOWN
  (NULL), never a laundered placeholder;
* idempotency + fail-softness — a re-run of the same session's slate collides
  on the ledger's natural key, and no writer failure can reach the caller.
"""

from __future__ import annotations

import inspect
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sibyl.execution.equities_slate_ledger import (
    EQUITIES_SLATE_DOMAIN,
    EQUITY_CONTRACT_PREFIX,
    EquitiesSlateLedger,
    SlateName,
    equity_contract_id,
    rank_names,
    slate_decision_time,
    slate_event_ticker,
    ticker_from_contract_id,
)
from sibyl.learning.alpha_event_ledger import (
    MARKET_PRICE_UNKNOWN_KEY,
    AlphaEventLedger,
    mint_signal_provenance,
)

# A Wednesday afternoon in New York: 2026-08-05 10:30 ET == 14:30 UTC.
AS_OF = datetime(2026, 8, 5, 14, 30, tzinfo=UTC)


# ── Fakes ───────────────────────────────────────────────────────────────────


class _FakeLedgerDb:
    """In-memory stand-in for ``SibylDatabase`` that ENFORCES the natural key.

    ``alpha_event_ledger_natural_key`` is ``UNIQUE (model_id, model_version,
    contract_id, predicted_at)`` and the ledger inserts with ``ON CONFLICT ...
    DO NOTHING``. A fake that appended every INSERT unconditionally would make
    the idempotency test vacuous, so this one asserts the conflict clause is
    really there and then applies it.
    """

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._keys: set[tuple[Any, ...]] = set()

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        params = params or ()
        if not query.lstrip().startswith("INSERT INTO alpha_event_ledger"):
            return
        assert "ON CONFLICT ON CONSTRAINT alpha_event_ledger_natural_key DO NOTHING" in query, (
            "the ledger INSERT lost its natural-key conflict clause — the "
            "idempotency this fake simulates would no longer exist in PG"
        )
        match = re.search(r"\((.*?)\)\s*VALUES", query, re.DOTALL)
        assert match is not None
        cols = [c.strip() for c in match.group(1).split(",")]
        row = dict(zip(cols, params, strict=True))
        key = (
            row["model_id"],
            row["model_version"],
            row["contract_id"],
            row["predicted_at"],
        )
        if key in self._keys:
            return  # ON CONFLICT DO NOTHING
        self._keys.add(key)
        self.rows.append(row)

    def execute_returning(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        return None

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        return []


class _ExplodingLedger:
    """A ledger whose write always raises — the fail-soft probe."""

    def __init__(self) -> None:
        self.calls = 0

    def record_prediction(self, *args: Any, **kwargs: Any) -> str | None:
        self.calls += 1
        raise RuntimeError("PG is down")


class _NullLedger:
    """A ledger whose write always returns ``None`` (the no-DB fail-soft path)."""

    def __init__(self) -> None:
        self.calls = 0

    def record_prediction(self, *args: Any, **kwargs: Any) -> str | None:
        self.calls += 1
        return None


def _writer(db: _FakeLedgerDb) -> EquitiesSlateLedger:
    return EquitiesSlateLedger(ledger=AlphaEventLedger(db=db))


def _names(**price_kwargs: Any) -> list[SlateName]:
    return [
        SlateName(ticker="AAPL", rank=1, score=2.5, **price_kwargs),
        SlateName(ticker="MSFT", rank=2, score=1.0, **price_kwargs),
        SlateName(ticker="TSLA", rank=3, score=-0.5, **price_kwargs),
    ]


def _record(
    writer: EquitiesSlateLedger,
    names: list[SlateName],
    **kwargs: Any,
) -> Any:
    params: dict[str, Any] = {
        "model_id": "equities_v7",
        "model_version": 7,
        "as_of": AS_OF,
        "horizon_bucket": "90d",
    }
    params.update(kwargs)
    return writer.record_slate(names, **params)


# ── Identity: a slate produces N rows keyed to the model that ranked it ─────


def test_slate_records_one_row_per_name_with_model_and_slate_identity():
    db = _FakeLedgerDb()
    result = _record(_writer(db), _names())

    assert result.attempted == 3
    assert result.recorded == 3
    assert len(db.rows) == 3

    by_contract = {r["contract_id"]: r for r in db.rows}
    assert set(by_contract) == {"EQ:AAPL", "EQ:MSFT", "EQ:TSLA"}
    for row in db.rows:
        assert row["model_id"] == "equities_v7"
        assert row["model_version"] == 7
        assert row["domain"] == EQUITIES_SLATE_DOMAIN == "equities"
        assert row["horizon_bucket"] == "90d"
        # Every name of one cross-section shares the slate key — the grouping a
        # cross-sectional rank IC (and a same-slate paired comparison against a
        # challenger) is computed over.
        assert row["event_ticker"] == "EQSLATE:2026-08-05"
        assert row["is_backtest"] is False

    assert by_contract["EQ:AAPL"]["predicted_rank"] == 1
    assert by_contract["EQ:MSFT"]["predicted_rank"] == 2
    assert by_contract["EQ:TSLA"]["predicted_rank"] == 3


def test_slate_id_disambiguates_two_slates_on_one_session_date():
    db = _FakeLedgerDb()
    _record(_writer(db), _names(), slate_id="core")
    assert db.rows[0]["event_ticker"] == "EQSLATE:2026-08-05:core"


def test_backtest_slate_is_tagged_so_it_never_pollutes_production():
    db = _FakeLedgerDb()
    _record(_writer(db), _names(), is_backtest=True)
    assert all(r["is_backtest"] is True for r in db.rows)


# ── Honesty: a ranker is not a binary forecaster ────────────────────────────


def test_rank_goes_in_predicted_rank_and_prob_is_nan_never_a_fabricated_number():
    db = _FakeLedgerDb()
    _record(_writer(db), _names())

    for row in db.rows:
        # predicted_prob is NOT NULL in the schema, and v7 emits an ordering,
        # not a calibrated P(YES). NaN is the only value that cannot be
        # mistaken for a forecast: a Brier/log-loss computed over it comes out
        # NaN (visible) instead of a plausible 0.25 (invisible).
        assert isinstance(row["predicted_prob"], float)
        assert math.isnan(row["predicted_prob"]), (
            "a rank was laundered into predicted_prob as a real number — that is "
            "a fabricated probability, which is exactly what this row must not do"
        )
        assert row["predicted_rank"] is not None


def test_side_and_edge_are_null_because_a_ranker_has_neither():
    db = _FakeLedgerDb()
    _record(_writer(db), _names())

    for row in db.rows:
        # There is no YES/NO side on an equity rank, and side_known exists
        # precisely to say so.
        assert row["side"] is None
        assert row["side_known"] is False
        # edge_cents = model_prob_cents - market_price_cents is undefined
        # without a probability. NULL, never 0 (which reads as "no edge").
        assert row["edge_cents"] is None


# ── Market-relativity: the decision-time quote, or an honest UNKNOWN ────────


def test_decision_price_is_recorded_in_integer_cents():
    db = _FakeLedgerDb()
    names = [
        SlateName(
            ticker="AAPL",
            rank=1,
            price_cents=18532,  # $185.32
            price_observed_at=AS_OF - timedelta(minutes=1),
        )
    ]
    result = _record(_writer(db), names)

    assert result.unknown_price == 0
    assert db.rows[0]["market_price_cents"] == 18532
    assert isinstance(db.rows[0]["market_price_cents"], int)


def test_missing_decision_price_is_null_and_marked_unknown_not_a_placeholder():
    db = _FakeLedgerDb()
    names = [SlateName(ticker="AAPL", rank=1, price_cents=None)]
    result = _record(_writer(db), names)

    assert result.recorded == 1
    assert result.unknown_price == 1
    # NULL, not a fabricated number — and the positive UNKNOWN marker must be
    # set, or the ledger's convenience fallback launders price_cents back into
    # the measurement column (the 50c-placeholder class of bug).
    assert db.rows[0]["market_price_cents"] is None
    assert result.unknown_price_reasons == {"no_quote": 1}


def test_price_without_an_observation_time_is_unknown():
    db = _FakeLedgerDb()
    names = [SlateName(ticker="AAPL", rank=1, price_cents=18532, price_observed_at=None)]
    result = _record(_writer(db), names)

    # An unstamped quote cannot be shown to be a decision-time observation, so
    # it is not recorded as one.
    assert db.rows[0]["market_price_cents"] is None
    assert result.unknown_price_reasons == {"no_observation_time": 1}


def test_price_observed_after_the_decision_is_rejected_as_lookahead():
    db = _FakeLedgerDb()
    names = [
        SlateName(
            ticker="AAPL",
            rank=1,
            price_cents=18532,
            price_observed_at=AS_OF + timedelta(seconds=1),
        )
    ]
    result = _record(_writer(db), names)

    assert db.rows[0]["market_price_cents"] is None
    assert result.unknown_price_reasons == {"lookahead": 1}


def test_stale_price_beyond_max_age_is_unknown():
    db = _FakeLedgerDb()
    names = [
        SlateName(
            ticker="AAPL",
            rank=1,
            price_cents=18532,
            price_observed_at=AS_OF - timedelta(hours=30),
        )
    ]
    result = _record(_writer(db), names, max_price_age=timedelta(hours=24))

    assert db.rows[0]["market_price_cents"] is None
    assert result.unknown_price_reasons == {"stale": 1}


def test_staleness_gate_is_opt_in_and_off_by_default():
    # An equity slate legitimately decides off the prior close, which can be
    # 65h old across a long weekend — so there is no defensible default bound.
    # The lookahead guard (which needs no threshold) still applies.
    db = _FakeLedgerDb()
    names = [
        SlateName(
            ticker="AAPL",
            rank=1,
            price_cents=18532,
            price_observed_at=AS_OF - timedelta(hours=65),
        )
    ]
    result = _record(_writer(db), names)
    assert result.unknown_price == 0
    assert db.rows[0]["market_price_cents"] == 18532


# ── Natural key: the same session's slate is idempotent ─────────────────────


def test_decision_time_is_the_ny_session_date_not_the_wall_clock():
    # 2026-08-05 23:30 UTC == 19:30 ET on the SAME NY session date.
    assert slate_decision_time(AS_OF) == datetime(2026, 8, 5, tzinfo=UTC)
    assert slate_decision_time(datetime(2026, 8, 5, 23, 30, tzinfo=UTC)) == datetime(
        2026, 8, 5, tzinfo=UTC
    )
    # 2026-08-06 02:00 UTC == 22:00 ET on 2026-08-05 — still the Aug-5 session.
    assert slate_decision_time(datetime(2026, 8, 6, 2, 0, tzinfo=UTC)) == datetime(
        2026, 8, 5, tzinfo=UTC
    )


def test_duplicate_slate_for_the_same_session_day_does_not_duplicate_rows():
    db = _FakeLedgerDb()
    writer = _writer(db)

    first = _record(writer, _names())
    # Same slate, re-run four hours later (a retry, a restart, a second cron).
    second = _record(writer, _names(), as_of=AS_OF + timedelta(hours=4))

    assert first.recorded == 3
    assert len(db.rows) == 3, (
        "the re-run minted rows under a NEW predicted_at, so the natural key "
        "could not collide — the equities analogue of the 11x economics "
        "double-count"
    )
    # The writer still ATTEMPTS the write (a partial first pass must be
    # retryable); PG's ON CONFLICT is what makes it a no-op.
    assert second.attempted == 3
    assert {r["predicted_at"] for r in db.rows} == {datetime(2026, 8, 5, tzinfo=UTC)}


# ── Fail-soft ───────────────────────────────────────────────────────────────


def test_writer_failure_does_not_propagate_to_the_caller():
    ledger = _ExplodingLedger()
    writer = EquitiesSlateLedger(ledger=ledger)
    result = writer.record_slate(_names(), model_id="equities_v7", model_version=7, as_of=AS_OF)

    assert ledger.calls == 3  # one name failing must not abort the rest
    assert result.recorded == 0
    assert result.errors == 3


def test_ledger_returning_none_is_not_counted_as_recorded():
    ledger = _NullLedger()
    writer = EquitiesSlateLedger(ledger=ledger)
    result = writer.record_slate(_names(), model_id="equities_v7", model_version=7, as_of=AS_OF)

    assert ledger.calls == 3
    assert result.recorded == 0
    assert result.errors == 0  # a no-DB no-op is not an error


def test_missing_model_identity_is_loud_and_writes_nothing():
    db = _FakeLedgerDb()
    writer = _writer(db)
    result = writer.record_slate(_names(), model_id="", model_version=None, as_of=AS_OF)

    assert db.rows == []
    assert result.recorded == 0
    assert result.errors == 3, "an unattributable slate must be counted, not silently skipped"


# ── Record-only ─────────────────────────────────────────────────────────────


def test_record_is_never_an_order():
    import sibyl.execution.equities_slate_ledger as mod

    src = inspect.getsource(mod)
    for forbidden in ("submit_order", "place_order", "to_order", "TradeExecutor"):
        assert forbidden not in src, (
            f"{forbidden} appears in a RECORD-ONLY module — this writer must "
            "never place, size, or influence an order"
        )
    # The record object carries no tradeable quantity.
    rec = mod._SlateRecord(
        contract_id="EQ:AAPL",
        strategy="equities_slate",
        created_at=AS_OF,
        price_cents=None,
    )
    assert rec.quantity == 0


# ── Structural contract with the ledger ─────────────────────────────────────


def test_record_object_supplies_every_attribute_the_ledger_reads():
    """The record object stands in for ``Signal`` on the ledger's write path.

    A future ledger refactor that reads one more ``signal.<attr>`` would make
    every equities write raise inside the ledger's own fail-soft wrapper — i.e.
    silently drop back to zero rows, the exact condition this module exists to
    fix. Pin the contract instead of trusting it.
    """
    import sibyl.execution.equities_slate_ledger as mod

    sources = "\n".join(
        inspect.getsource(fn)
        for fn in (
            AlphaEventLedger.record_prediction,
            AlphaEventLedger._record_prediction,
            mint_signal_provenance,
        )
    )
    read = set(re.findall(r"signal\.([a-zA-Z_]+)", sources))
    read |= set(re.findall(r"getattr\(\s*signal,\s*\"([a-zA-Z_]+)\"", sources))
    assert read, "attribute scan found nothing — the regex has rotted"

    rec = mod._SlateRecord(
        contract_id="EQ:AAPL",
        strategy="equities_slate",
        created_at=AS_OF,
        price_cents=None,
    )
    missing = sorted(a for a in read if not hasattr(rec, a))
    assert not missing, f"ledger reads attributes the record object lacks: {missing}"


def test_unknown_price_marker_is_the_repo_convention():
    db = _FakeLedgerDb()
    writer = _writer(db)
    seen: list[dict[str, Any]] = []

    real = writer._ledger.record_prediction

    def _spy(signal: Any, **kwargs: Any) -> Any:
        seen.append(dict(signal.metadata or {}))
        return real(signal, **kwargs)

    writer._ledger.record_prediction = _spy  # type: ignore[method-assign]
    _record(writer, [SlateName(ticker="AAPL", rank=1, price_cents=None)])

    assert seen[0].get(MARKET_PRICE_UNKNOWN_KEY) is True


# ── Pure helpers ────────────────────────────────────────────────────────────


def test_contract_id_is_namespaced_and_round_trips():
    assert equity_contract_id("aapl") == "EQ:AAPL"
    assert EQUITY_CONTRACT_PREFIX == "EQ:"
    assert ticker_from_contract_id("EQ:AAPL") == "AAPL"
    assert ticker_from_contract_id("EQ:BRK.B") == "BRK.B"
    assert ticker_from_contract_id("KXBTC-26JUN0508-B62000") is None


def test_hyphenated_ticker_keeps_its_slate_event_ticker():
    # The ledger's default event_ticker strips a trailing -SUFFIX (the binary
    # correlated-bet spine), which would mangle EQ:RDS-A into EQ:RDS. The
    # writer must always pass the slate key explicitly.
    db = _FakeLedgerDb()
    _record(_writer(db), [SlateName(ticker="RDS-A", rank=1)])

    assert db.rows[0]["contract_id"] == "EQ:RDS-A"
    assert db.rows[0]["event_ticker"] == "EQSLATE:2026-08-05"


def test_slate_event_ticker_shape():
    assert slate_event_ticker(datetime(2026, 8, 5, tzinfo=UTC)) == "EQSLATE:2026-08-05"
    assert (
        slate_event_ticker(datetime(2026, 8, 5, tzinfo=UTC), slate_id="core")
        == "EQSLATE:2026-08-05:core"
    )


def test_rank_names_orders_by_score_descending_with_deterministic_ties():
    ranked = rank_names({"MSFT": 1.0, "AAPL": 2.5, "TSLA": 1.0, "NVDA": -3.0})
    assert [n.ticker for n in ranked] == ["AAPL", "MSFT", "TSLA", "NVDA"]
    assert [n.rank for n in ranked] == [1, 2, 3, 4]
    # Ties (MSFT/TSLA at 1.0) break on ticker ascending, so a re-run of the same
    # scores yields the same ranks — a non-deterministic order would make the
    # rank IC irreproducible.
    assert rank_names({"TSLA": 1.0, "MSFT": 1.0}) == rank_names({"MSFT": 1.0, "TSLA": 1.0})


def test_rank_names_drops_non_finite_scores():
    ranked = rank_names({"AAPL": 2.0, "MSFT": float("nan"), "TSLA": 1.0})
    assert [n.ticker for n in ranked] == ["AAPL", "TSLA"]


def test_naive_as_of_is_treated_as_utc_not_rejected():
    db = _FakeLedgerDb()
    _record(_writer(db), [SlateName(ticker="AAPL", rank=1)], as_of=datetime(2026, 8, 5, 14, 30))
    assert db.rows[0]["predicted_at"] == datetime(2026, 8, 5, tzinfo=UTC)


def test_empty_slate_is_a_no_op():
    db = _FakeLedgerDb()
    result = _record(_writer(db), [])
    assert (result.attempted, result.recorded, result.errors) == (0, 0, 0)
    assert db.rows == []


@pytest.mark.parametrize("bad", ["", "   "])
def test_blank_ticker_is_skipped_not_recorded_as_an_empty_contract(bad: str):
    db = _FakeLedgerDb()
    result = _record(_writer(db), [SlateName(ticker=bad, rank=1)])
    assert db.rows == []
    assert result.errors == 1
