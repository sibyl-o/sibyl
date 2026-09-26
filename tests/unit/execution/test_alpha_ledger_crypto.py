"""ADR-021 PR-3a: the LiveTrader alpha-ledger record path for crypto.

Covers the live-path change that widens the NFL-only gate to crypto and stamps
the scalar-bracket geometry + decision→settle horizon + decision-time regime onto
the ledger row. The geometry/horizon extractors are tested directly; the full
``_record_alpha_prediction`` method is exercised on a ``__new__``-constructed
LiveTrader with only the handful of attributes it touches (the real method,
including the gate + provenance mint + regime stamp), writing to an in-memory
ledger DB.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from sibyl.execution.live_trader import (
    _GAME_START_GUARDED_DOMAINS,
    _LEDGER_DOMAINS,
    NOT_A_GAME,
    LiveTrader,
    _crypto_horizon_bucket,
    _crypto_scalar_bracket_fields,
)
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal


def _sig(cid: str, *, domain: str = "crypto", created: datetime | None = None) -> Signal:
    return Signal(
        contract_id=cid,
        side=Side.YES,
        quantity=1,
        price_cents=50,
        edge_cents=0,
        model_prob=0.5,
        confidence=0.5,
        strategy="directional",
        domain=domain,
        metadata={},
        created_at=created or datetime.now(UTC),
    )


# A pre-game decision time for the JUN30 21:40 ET (= JUL 1 01:40 UTC) test contract,
# so recording-behavior tests pass the PR-C game-start guard (a genuine forecast).
_PREGAME = datetime(2026, 6, 30, 12, 0, tzinfo=UTC)


# ── Gate constant ───────────────────────────────────────────────────────────


def test_ledger_domains_admits_nfl_crypto_mlb_weather_economics_and_nhl():
    assert _LEDGER_DOMAINS == frozenset({"nfl", "crypto", "mlb", "weather", "economics", "nhl"})
    # PR-3b added mlb (binary); ADR-021 #52-weather activates weather (CRPS); PR3 adds
    # economics RECORD-ONLY (mixed binary+Fed-partition geometry — scoring deferred,
    # recording starts the monthly clock). 2026-07-01 fans out nhl (pure binary like mlb;
    # settler + _RESULT_RESOLVABLE_DOMAINS already wired) — off-season so rows accrue at
    # season open, the STRUCTURAL fix.
    assert "mlb" in _LEDGER_DOMAINS
    assert "weather" in _LEDGER_DOMAINS
    assert "economics" in _LEDGER_DOMAINS
    assert "nhl" in _LEDGER_DOMAINS


# ── Geometry extraction ─────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _clear_scan_cache():
    """The scanned-market cache is process-global; isolate every test."""
    from sibyl.domains.crypto.bracket_scan import clear_scanned_markets

    clear_scanned_markets()
    yield
    clear_scanned_markets()


def _scan(ticker: str, strike_type: str, *, floor: float | None = None, cap: float | None = None):
    """Publish one venue market object into the scan cache."""
    from sibyl.domains.crypto.bracket_scan import register_scanned_markets

    register_scanned_markets(
        [
            {
                "ticker": ticker,
                "strike_type": strike_type,
                "floor_strike": floor,
                "cap_strike": cap,
            }
        ]
    )


def test_scalar_bracket_fields_below_tail():
    _scan("KXBTC-26JUN0508-B62000", "less", cap=62000.0)
    event_ticker, st, floor, cap = _crypto_scalar_bracket_fields(_sig("KXBTC-26JUN0508-B62000"))
    assert event_ticker == "KXBTC-26JUN0508"
    assert st == "less"  # a below tail
    assert floor is None
    assert cap == 62000.0


def test_scalar_bracket_fields_above_tail():
    _scan("KXBTC-26JUN0508-T62000", "greater", floor=62000.0)
    event_ticker, st, floor, cap = _crypto_scalar_bracket_fields(_sig("KXBTC-26JUN0508-T62000"))
    assert event_ticker == "KXBTC-26JUN0508"
    assert st == "greater"
    assert floor == 62000.0
    assert cap is None


def test_scalar_bracket_fields_refuse_a_ticker_the_venue_never_described():
    """#2283: the ``T``/``B`` letter is a rung label, not a direction.

    With no scanned market for the contract there is no geometry to stamp, and
    a guess would be written into an append-only ledger that is later scored
    against the venue's own settlement. The event key survives (a pure string
    split); the three geometry columns land NULL and the completeness gate
    drops the event from scoring.
    """
    for ticker in ("KXBTC-26JUN0508-B62000", "KXBTC-26JUN0508-T62000"):
        event_ticker, st, floor, cap = _crypto_scalar_bracket_fields(_sig(ticker))
        assert event_ticker == "KXBTC-26JUN0508"
        assert (st, floor, cap) == (None, None, None)


def test_the_same_letter_takes_the_direction_the_venue_gives_it():
    """One ticker, two scans, two directions — what a letter cannot express."""
    ticker = "KXBTC-26JUN0508-T62000"
    _scan(ticker, "greater", floor=62000.0)
    _, st_a, floor_a, cap_a = _crypto_scalar_bracket_fields(_sig(ticker))
    _scan(ticker, "less", cap=62000.0)
    _, st_b, floor_b, cap_b = _crypto_scalar_bracket_fields(_sig(ticker))
    assert (st_a, floor_a, cap_a) == ("greater", 62000.0, None)
    assert (st_b, floor_b, cap_b) == ("less", None, 62000.0)


def test_horizon_bucket_is_real_not_constant():
    # Decision 09:00 UTC, expiry 12:00 UTC (8AM ET June 5 = EDT) → 3h → "1-4h".
    sig = _sig("KXBTC-26JUN0508-T62000", created=datetime(2026, 6, 5, 9, 0, tzinfo=UTC))
    assert _crypto_horizon_bucket(sig) == "1-4h"
    # An unparseable expiry falls back to "unknown" (never a fabricated constant).
    assert _crypto_horizon_bucket(_sig("KXBTC-GENERIC")) == "unknown"


# The alpha-format ticker ``KXBTC-26JUN0508-T62000`` settles 2026-06-05 08:00 ET;
# June is EDT (UTC-4), so the instant is 12:00 UTC. The test above already rests
# on that (09:00 -> 3h -> "1-4h"); the table below re-asserts it from the parser
# as a precondition so a DST or parser change cannot silently shift every row.
_HORIZON_TICKER = "KXBTC-26JUN0508-T62000"
_HORIZON_EXPIRY_UTC = datetime(2026, 6, 5, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("hours_before_expiry", "bucket"),
    [
        (0.5, "<=1h"),
        (1.0, "<=1h"),
        (1.01, "1-4h"),
        (4.0, "1-4h"),
        (4.01, "4-24h"),
        (24.0, "4-24h"),
        (24.01, "1-7d"),
        (168.0, "1-7d"),
        (168.01, ">7d"),
        (720.0, ">7d"),
    ],
)
def test_horizon_bucket_boundaries(hours_before_expiry, bucket):
    """Both sides of every boundary (#2301 item 6).

    ``horizon_bucket`` is part of the natural key of ``model_performance_series``,
    so a bucket that silently collapses into its neighbour merges distinct
    series. The only horizons any test reached were 3h and "unknown": the
    ``4-24h``, ``1-7d`` and ``>7d`` branches were unexecuted, and any of them
    could be re-labelled without a test noticing. The two readings — each
    threshold its own bucket, or a collapsed one — are separated by a value
    just inside and just outside each boundary.
    """
    from sibyl.domains.crypto.parser import CryptoContractParser

    fields = CryptoContractParser().parse_expiry_fields(_HORIZON_TICKER)
    assert fields is not None
    assert (fields["expiry_hour_utc"], fields["expiry_minute_utc"]) == (12, 0)  # precondition
    decided = _HORIZON_EXPIRY_UTC - timedelta(hours=hours_before_expiry)
    assert _crypto_horizon_bucket(_sig(_HORIZON_TICKER, created=decided)) == bucket


# ── Full live-path stamping via _record_alpha_prediction ────────────────────


class _FakeLedgerDb:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        params = params or ()
        if query.lstrip().startswith("INSERT INTO alpha_event_ledger"):
            cols = [
                c.strip()
                for c in re.search(r"\((.*?)\)\s*VALUES", query, re.DOTALL).group(1).split(",")
            ]
            self.rows.append(dict(zip(cols, params, strict=True)))

    def execute_returning(self, query: str, params: tuple[Any, ...] | None = None):
        return None

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        params = params or ()
        q = query.strip()
        if q.startswith("SELECT prediction_id, model_id, model_version, regime_id"):
            assert "FROM alpha_event_ledger" in q
            assert "settled_at IS NULL" in q
            assert q.count("%s") == len(params), (q, params)  # as the PG driver would
            contract_id = params[0]
            scoped = "model_id = %s" in q  # the caller's own model (#2357)
            open_rows = [
                r
                for r in self.rows
                if r.get("contract_id") == contract_id
                and r.get("settled_at") is None
                and (not scoped or r.get("model_id") == params[1])
            ]
            open_rows.sort(key=lambda r: r.get("predicted_at") or "", reverse=True)
            return [
                {
                    "prediction_id": r.get("prediction_id"),
                    "model_id": r.get("model_id"),
                    "model_version": r.get("model_version"),
                    "regime_id": r.get("regime_id"),
                }
                for r in open_rows[:1]
            ]
        raise AssertionError(f"unexpected fetch_all_dicts query: {q}")


def _make_trader(
    db: _FakeLedgerDb,
    *,
    tournament_model_id: str = "crypto_v16b",
    production_model_id: str = "",
    model_cache: dict[str, tuple[int, str]] | None = None,
    ledger_domain: str = "",
) -> LiveTrader:
    """A LiveTrader with only the attributes _record_alpha_prediction reads."""
    lt = LiveTrader.__new__(LiveTrader)
    lt._config = SimpleNamespace(
        tournament_model_id=tournament_model_id,
        production_model_id=production_model_id,
        tournament_variant="",
        ledger_domain=ledger_domain,
    )
    # Pre-seed the model-identity cache so the registry is never queried.
    lt._alpha_model_cache = model_cache or {"crypto_v16b": (1, "models/crypto_v16b")}
    lt._cycle_signals = [{"regime": 2}]  # decision-time regime = 2 (bear)
    lt._alpha_ledger = AlphaEventLedger(db=db)
    lt._signal_registry = {}
    lt._forecast_seen = set()  # record-once dedup for _RECORD_ONCE_DOMAINS
    # PR-C game-start guard state (set in __init__, but this uses __new__)
    lt._game_start_cache = {}
    lt._record_skipped_game_started = {}
    lt._record_skipped_no_game_start = {}
    lt._skipped_contracts_logged = set()
    lt._nfl_db_missing_warned = False
    lt._nhl_db_missing_warned = False
    return lt


def test_record_alpha_prediction_stamps_crypto_geometry_regime_horizon():
    db = _FakeLedgerDb()
    lt = _make_trader(db)
    _scan("KXBTC-26JUN0508-B62000", "less", cap=62000.0)
    sig = _sig("KXBTC-26JUN0508-B62000", created=datetime(2026, 6, 5, 9, 0, tzinfo=UTC))

    lt._record_alpha_prediction(sig)

    assert len(db.rows) == 1
    row = db.rows[0]
    # Provenance spine resolved + stamped.
    assert row["model_id"] == "crypto_v16b"
    assert row["model_version"] == 1
    assert row["domain"] == "crypto"
    # Decision-time regime (from _get_regime_state on _cycle_signals) → "2".
    assert row["regime_id"] == "2"
    # Scalar-bracket geometry captured for RPS ordering.
    assert row["strike_type"] == "less"
    assert row["floor_strike"] is None
    assert row["cap_strike"] == 62000.0
    # event_ticker = scalar_bracket_event_id (the partition key the scoreboard groups on).
    assert row["event_ticker"] == "KXBTC-26JUN0508"
    # Real decision→settle horizon bucket (not a constant).
    assert row["horizon_bucket"] == "1-4h"
    # Metadata mints carry through onto the signal too.
    assert sig.metadata["prediction_id"]
    assert sig.metadata["regime_id"] == "2"


def test_record_alpha_prediction_stamps_null_geometry_for_an_unscanned_contract():
    """The row still lands — with the geometry columns honestly empty (#2283).

    The horizon bucket survives because the expiry IS in the ticker; only the
    direction is unknown.
    """
    db = _FakeLedgerDb()
    lt = _make_trader(db)
    sig = _sig("KXBTC-26JUN0508-B62000", created=datetime(2026, 6, 5, 9, 0, tzinfo=UTC))

    lt._record_alpha_prediction(sig)

    assert len(db.rows) == 1
    row = db.rows[0]
    assert row["strike_type"] is None
    assert row["floor_strike"] is None
    assert row["cap_strike"] is None
    assert row["event_ticker"] == "KXBTC-26JUN0508"
    assert row["horizon_bucket"] == "1-4h"


def test_record_alpha_prediction_skips_non_ledger_domain():
    db = _FakeLedgerDb()
    lt = _make_trader(db)
    # equities is deliberately NOT in _LEDGER_DOMAINS — it measures via the separate
    # persist_equities_rank_ic_point / festina path, not the settlement-bus ledger. The
    # domain gate drops it. (nhl WAS the example here until it fanned out 2026-07-01.)
    lt._record_alpha_prediction(_sig("EQ-AAPL", domain="equities"))
    assert db.rows == []  # equities is not in _LEDGER_DOMAINS → no row


def test_record_alpha_prediction_records_economics_record_only():
    # PR3 economics record-only: economics paper book has no [tournament] block, so the
    # @production-resolved production_model_id is the model-id source. A binary-shaped
    # row lands (no scalar-bracket geometry — economics scoring is deferred). The Fed
    # partition contract is recorded same as a threshold strike (record-only doesn't
    # distinguish geometry; the per-prefix scorer does, later).
    db = _FakeLedgerDb()
    lt = _make_trader(
        db,
        tournament_model_id="",
        production_model_id="economics_bayesian_v3",
        model_cache={"economics_bayesian_v3": (3, "models/economics_bayesian_v3")},
        ledger_domain="economics",
    )
    lt._record_alpha_prediction(_sig("KXFEDDECISION-26MAR-H0", domain="economics"))

    assert len(db.rows) == 1
    row = db.rows[0]
    assert row["model_id"] == "economics_bayesian_v3"
    assert row["model_version"] == 3
    assert row["domain"] == "economics"
    # Record-only → binary-shaped, NO scalar-bracket geometry stamped (deferred).
    assert row["strike_type"] is None
    assert row["floor_strike"] is None
    assert row["cap_strike"] is None


def test_record_alpha_prediction_economics_records_once_per_contract():
    # _RECORD_ONCE_DOMAINS: economics re-scores the same monthly-print contracts
    # every 60s cycle and the ledger natural key includes predicted_at, so without
    # the once-forever guard each contract wrote ~230 duplicate rows/day.
    db = _FakeLedgerDb()
    lt = _make_trader(
        db,
        tournament_model_id="",
        production_model_id="economics_bayesian_v3",
        model_cache={"economics_bayesian_v3": (3, "models/economics_bayesian_v3")},
        ledger_domain="economics",
    )
    lt._record_alpha_prediction(_sig("KXCPI-26MAR-T3.3", domain="economics"))
    lt._record_alpha_prediction(_sig("KXCPI-26MAR-T3.3", domain="economics"))  # next cycle

    assert len(db.rows) == 1  # second cycle deduped
    # A DIFFERENT contract still records.
    lt._record_alpha_prediction(_sig("KXGDP-26Q1-T2.0", domain="economics"))
    assert len(db.rows) == 2


def test_record_once_guard_not_set_when_ledger_write_fails():
    # Seen-after-write (panel-approved 2026-07-02): a FAILED ledger write must NOT
    # mark the contract seen — record_prediction is fail-soft (returns None, never
    # raises), so an unconditional _forecast_seen.add orphaned the forecast until
    # restart (the weather precedent documents the write-then-mark contract). The
    # failed contract must be re-attempted next cycle and recorded once healed.
    class _FlakyDb(_FakeLedgerDb):
        def __init__(self) -> None:
            super().__init__()
            self.fail = True

        def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
            if self.fail and query.lstrip().startswith("INSERT INTO alpha_event_ledger"):
                raise RuntimeError("transient db blip")
            super().execute(query, params)

    db = _FlakyDb()
    lt = _make_trader(
        db,
        tournament_model_id="",
        production_model_id="weather_v2",
        model_cache={"weather_v2": (2, "models/weather_v2")},
        ledger_domain="weather",
    )
    cid = "KXHIGHNY-26JUN10-B74.5"
    lt._record_alpha_prediction(_sig(cid, domain="weather"))
    assert db.rows == []  # the write failed
    assert cid not in lt._forecast_seen  # NOT marked seen — retries next cycle

    db.fail = False  # DB healed
    lt._record_alpha_prediction(_sig(cid, domain="weather"))  # next cycle re-attempts
    assert len(db.rows) == 1  # recorded on the retry
    assert cid in lt._forecast_seen  # marked seen only after the durable write


def test_record_alpha_prediction_weather_still_records_once():
    # Weather (CRPS pre-gate) behavior is unchanged by the _RECORD_ONCE_DOMAINS
    # widening — still once-forever per contract.
    db = _FakeLedgerDb()
    lt = _make_trader(
        db,
        tournament_model_id="",
        production_model_id="weather_v2",
        model_cache={"weather_v2": (2, "models/weather_v2")},
        ledger_domain="weather",
    )
    lt._record_alpha_prediction(_sig("KXHIGHNY-26JUN10-B74.5", domain="weather"))
    lt._record_alpha_prediction(_sig("KXHIGHNY-26JUN10-B74.5", domain="weather"))
    assert len(db.rows) == 1


def test_record_alpha_prediction_mlb_records_once_per_contract():
    # 2026-07-13 flood fix: mlb (and nfl/nhl) joined _RECORD_ONCE_DOMAINS. The
    # approved-signal record call fires every 30s poll cycle, and predicted_at=now()
    # in the ledger natural key meant each contract wrote 10-30 duplicate now()-stamped
    # rows (the 07-11/12 MLB lookahead-contamination burst). Now dedups to ONE row per
    # contract, like economics.
    db = _FakeLedgerDb()
    lt = _make_trader(
        db,
        tournament_model_id="",
        production_model_id="mlb_v1",
        model_cache={"mlb_v1": (1, "models/mlb_v1")},
        ledger_domain="mlb",
    )
    cid = "KXMLBGAME-26JUN302140LAASEA-LAA"
    lt._record_alpha_prediction(_sig(cid, domain="mlb", created=_PREGAME))
    lt._record_alpha_prediction(_sig(cid, domain="mlb", created=_PREGAME))
    assert len(db.rows) == 1
    assert cid in lt._forecast_seen


def test_record_alpha_prediction_nfl_nhl_record_once_per_contract():
    # nfl + nhl are both game-start-guarded (PR-C2/C3): record-once is checked BEFORE
    # the guard, so a genuine pre-game forecast still records exactly once across
    # repeated cycles. Each needs a wired trader + resolvable start (fixtures below).
    db = _FakeLedgerDb()
    lt = _nfl_trader(db)
    pregame = _sig(_NFL_GAME, domain="nfl", created=datetime(2026, 9, 1, 12, 0, tzinfo=UTC))
    lt._record_alpha_prediction(pregame)
    lt._record_alpha_prediction(pregame)
    assert len(db.rows) == 1, "nfl should record once per contract"

    db = _FakeLedgerDb()
    lt = _nhl_trader(db)
    pregame = _sig(_NHL_GAME, domain="nhl", created=datetime(2026, 10, 1, 12, 0, tzinfo=UTC))
    lt._record_alpha_prediction(pregame)
    lt._record_alpha_prediction(pregame)
    assert len(db.rows) == 1, "nhl should record once per contract"


def test_record_alpha_prediction_mlb_distinct_contracts_still_record():
    # Record-once is PER CONTRACT, not per domain — two DIFFERENT mlb contracts (e.g.
    # both sides of a game, which are side-specific Kalshi ids) must each record.
    # Guards against the seen-set becoming a domain-wide kill-switch.
    db = _FakeLedgerDb()
    lt = _make_trader(
        db,
        tournament_model_id="",
        production_model_id="mlb_v1",
        model_cache={"mlb_v1": (1, "models/mlb_v1")},
        ledger_domain="mlb",
    )
    lt._record_alpha_prediction(
        _sig("KXMLBGAME-26JUN302140LAASEA-LAA", domain="mlb", created=_PREGAME)
    )
    lt._record_alpha_prediction(
        _sig("KXMLBGAME-26JUN302140LAASEA-SEA", domain="mlb", created=_PREGAME)
    )
    assert len(db.rows) == 2  # distinct contract_ids → distinct rows


def test_record_alpha_prediction_uses_production_model_id_for_binary_mlb():
    # ADR-021 PR-3b: sports paper books have NO [tournament] block
    # (tournament_model_id=""), so the @production-resolved production_model_id is
    # the alpha-ledger model_id source. A binary (mlb) signal must record a row.
    db = _FakeLedgerDb()
    lt = _make_trader(
        db,
        tournament_model_id="",
        production_model_id="mlb_v1",
        model_cache={"mlb_v1": (1, "models/mlb_v1")},
    )
    sig = _sig("KXMLBGAME-26JUN302140LAASEA-LAA", domain="mlb", created=_PREGAME)

    lt._record_alpha_prediction(sig)

    assert len(db.rows) == 1
    row = db.rows[0]
    assert row["model_id"] == "mlb_v1"
    assert row["model_version"] == 1
    assert row["domain"] == "mlb"
    # Binary domain → no crypto scalar-bracket geometry stamped.
    assert row["strike_type"] is None
    assert row["floor_strike"] is None
    assert row["cap_strike"] is None
    # Provenance still mints onto the signal.
    assert sig.metadata["prediction_id"]
    assert sig.metadata["model_id"] == "mlb_v1"


def test_record_alpha_prediction_resolves_empty_domain_for_single_domain_book():
    # The strategy leaves signal.domain EMPTY on exit (TRIM/EXIT) signals and
    # whenever the registry/prediction didn't resolve it at construction. A
    # single-domain book must still record: the fallback resolves the domain from
    # the process (_process_ledger_domain → config.ledger_domain) and stamps it
    # back. Without this fix mlb recorded ZERO rows in production despite being in
    # _LEDGER_DOMAINS (the empty-domain gate dropped every signal).
    db = _FakeLedgerDb()
    lt = _make_trader(
        db,
        tournament_model_id="",
        production_model_id="mlb_v1",
        model_cache={"mlb_v1": (1, "models/mlb_v1")},
        ledger_domain="mlb",  # process-level domain for the single-domain mlb book
    )
    sig = _sig("KXMLBGAME-26JUN302140LAASEA-LAA", domain="", created=_PREGAME)  # empty domain!

    lt._record_alpha_prediction(sig)

    assert len(db.rows) == 1
    row = db.rows[0]
    assert row["domain"] == "mlb"  # resolved from the process domain, not ""
    assert row["model_id"] == "mlb_v1"
    # Stamped back onto the signal so the registry + SettlementEvent carry it too.
    assert sig.domain == "mlb"


# ── Crash-durable settlement identity recovery (task #51) ───────────────────


def test_recover_ledger_identity_returns_open_row_identity():
    db = _FakeLedgerDb()
    recorder = _make_trader(db)
    sig = _sig("KXBTC-26JUN0508-B62000", created=datetime(2026, 6, 5, 9, 0, tzinfo=UTC))
    recorder._record_alpha_prediction(sig)
    assert len(db.rows) == 1

    # A fresh trader (post-restart, SAME book config) recovers identity off the
    # durable PG row: its own model's row (#2357).
    lt = LiveTrader.__new__(LiveTrader)
    lt._config = recorder._config
    lt._alpha_ledger = AlphaEventLedger(db=db)
    recovered = lt._recover_ledger_identity(sig.contract_id)
    assert recovered is not None
    assert recovered["model_id"] == "crypto_v16b"
    assert recovered["model_version"] == 1
    assert recovered["regime_id"] == "2"
    assert recovered["prediction_id"]


def test_recover_ledger_identity_lazily_constructs_ledger():
    # The settle path may hit recovery before any prediction was recorded this
    # process (ungraceful restart) → _alpha_ledger is None and must be built.
    db = _FakeLedgerDb()
    recorder = _make_trader(db)
    sig = _sig("KXBTC-26JUN0508-T62000", created=datetime(2026, 6, 5, 9, 0, tzinfo=UTC))
    recorder._record_alpha_prediction(sig)

    lt = LiveTrader.__new__(LiveTrader)
    lt._config = recorder._config
    lt._alpha_ledger = None  # nothing recorded in THIS (restarted) process yet

    # Patch AlphaEventLedger() (no-arg) construction to use our in-memory db.
    import sibyl.learning.alpha_event_ledger as ael

    orig = ael.AlphaEventLedger
    try:
        ael.AlphaEventLedger = lambda: orig(db=db)  # type: ignore[assignment,misc]
        recovered = lt._recover_ledger_identity(sig.contract_id)
    finally:
        ael.AlphaEventLedger = orig  # type: ignore[misc]
    assert lt._alpha_ledger is not None  # lazily constructed
    assert recovered is not None
    assert recovered["model_id"] == "crypto_v16b"


def test_settlement_event_recovers_identity_when_registry_lost():
    """The crash scenario (ADR-021 task #51), recovery half.

    An open ledger row exists (recorded at decision time, durable in PG), but
    the in-memory ``_signal_registry`` entry is GONE (ungraceful restart). The
    settlement-construction merge logic must recover model identity from the
    ledger so the constructed ``SettlementEvent`` carries model_id + version —
    without it BOTH the ledger back-fill and the scoreboard silently drop it.

    NOT end-to-end: the merge below is a COPY of ``_settle_expired``'s, driven by
    hand; only the record and ``_recover_ledger_identity`` are the real code. The
    real merge is driven in ``test_ledger_identity_scope.py``.
    """
    db = _FakeLedgerDb()
    recorder = _make_trader(db)
    sig = _sig("KXBTC-26JUN0508-B62000", created=datetime(2026, 6, 5, 9, 0, tzinfo=UTC))
    recorder._record_alpha_prediction(sig)

    # --- post-restart trader (same book config): registry lost ---
    lt = LiveTrader.__new__(LiveTrader)
    lt._config = recorder._config
    lt._alpha_ledger = AlphaEventLedger(db=db)
    lt._signal_registry = {}  # the bug: every in-flight entry is gone
    contract_id = sig.contract_id

    sig_data = lt._signal_registry.pop(contract_id, {})  # {} — registry lost
    _meta = sig_data.get("metadata") or {}
    assert not _meta.get("model_version")  # bug precondition: no identity

    # The fix (mirrors _settle_expired): recover + merge (in-memory wins).
    domain = "crypto"
    if domain in _LEDGER_DOMAINS and not _meta.get("model_version"):
        recovered = lt._recover_ledger_identity(contract_id)
        if recovered:
            merged = dict(recovered)
            merged.update({k: v for k, v in _meta.items() if v is not None})
            _meta = merged

    ev = SettlementEvent(
        contract_id=contract_id,
        predicted_prob=0.5,
        outcome=True,
        realized_pnl_cents=10,
        side="yes",
        domain=domain,
        settled_at=datetime.now(UTC),
        prediction_id=_meta.get("prediction_id"),
        model_id=_meta.get("model_id"),
        model_version=_meta.get("model_version"),
        regime_id=_meta.get("regime_id"),
    )
    # Identity restored → the scoreboard (needs model_id AND model_version) and
    # the ledger back-fill (needs prediction_id) can now both score this event.
    assert ev.model_id == "crypto_v16b"
    assert ev.model_version == 1
    assert ev.prediction_id


@pytest.mark.parametrize(
    ("tournament", "production", "expected"),
    [
        pytest.param("t_model", "", "t_model", id="tournament"),
        pytest.param("", "p_model", "p_model", id="production"),
        pytest.param("t_model", "p_model", "t_model", id="both-tournament-wins"),
        pytest.param("", "", "", id="none"),
    ],
)
def test_a_book_records_and_recovers_under_one_identity(tournament, production, expected):
    """#2357 drift pin: the id a book RECORDS a prediction under is the id it RECOVERS by,
    for every config shape (one `_ledger_model_id` feeds both). A book with no
    config-level id still records under a signal-carried id, but a lost registry
    recovers nothing: there is no own identity to scope the lookup by."""
    db = _FakeLedgerDb()
    cache = {m: (1, f"models/{m}") for m in ("t_model", "p_model", "sig_model")}
    lt = _make_trader(
        db, tournament_model_id=tournament, production_model_id=production, model_cache=cache
    )
    sig = _sig("KXCPIYOY-26OCT-T3.0", domain="economics")
    sig.metadata = {"model_id": "sig_model"}
    lt._record_alpha_prediction(sig)
    assert [r["model_id"] for r in db.rows] == [expected or "sig_model"]

    asked: list[str] = []
    real_lookup = lt._alpha_ledger.lookup_open_identity

    def _spy(contract_id: str, *, model_id: str) -> Any:
        asked.append(model_id)
        return real_lookup(contract_id, model_id=model_id)

    lt._alpha_ledger.lookup_open_identity = _spy  # type: ignore[method-assign]
    recovered = lt._recover_ledger_identity(sig.contract_id)
    if expected:
        assert asked == [expected]
        assert recovered is not None and recovered["model_id"] == expected
    else:
        assert asked == []
        assert recovered is None


def test_record_and_recovery_both_read_the_one_helper(monkeypatch):
    """#2357 B1: the record site and the recovery scope CALL `_ledger_model_id()`, rather
    than each restating its body. The helper is patched to an id no config field holds;
    both sides must follow it (a copy of the body would record under the tournament id)."""
    monkeypatch.setattr(LiveTrader, "_ledger_model_id", lambda self: "helper_model")
    db = _FakeLedgerDb()
    cache = {m: (1, f"models/{m}") for m in ("t_model", "helper_model", "sig_model")}
    lt = _make_trader(db, tournament_model_id="t_model", model_cache=cache)
    sig = _sig("KXCPIYOY-26OCT-T3.0", domain="economics")
    sig.metadata = {"model_id": "sig_model"}
    lt._record_alpha_prediction(sig)
    assert [r["model_id"] for r in db.rows] == ["helper_model"]

    asked: list[str] = []

    def _spy(contract_id: str, *, model_id: str) -> Any:
        asked.append(model_id)
        return None

    lt._alpha_ledger.lookup_open_identity = _spy  # type: ignore[method-assign]
    lt._recover_ledger_identity(sig.contract_id)
    assert asked == ["helper_model"]


# ── ADR-021 #24 end-to-end: ensemble side='no' records P(YES), not P(bet side) ──


async def test_ensemble_no_side_signal_records_yes_prob_end_to_end():
    """The live crypto path: SignalEnsembleStrategy emits a side='no' combined
    signal → LiveTrader._record_alpha_prediction → ledger row. The recorded
    predicted_prob must be the calibrated P(YES) (the ensemble's forecast_prob
    stamp), NOT the side-relative blended model_prob — the exact bug that put
    Brier(p)=0.73-0.83 on every settled side='no' crypto ensemble row.
    """
    from sibyl.trading.signal_ensemble import SignalEnsembleStrategy

    class _Child:
        def __init__(self, name: str, signals: list[Signal]) -> None:
            self._name = name
            self._signals = signals

        @property
        def name(self) -> str:
            return self._name

        async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):
            return [s for s in self._signals if s.contract_id == contract_id]

    def _child_sig(model_prob: float) -> Signal:
        return Signal(
            contract_id="KXBTC-26JUN0508-B62000",
            side=Side.NO,
            quantity=1,
            price_cents=30,
            edge_cents=5,
            model_prob=model_prob,  # P(NO) — side-relative after the child's flip
            confidence=0.8,
            strategy="directional",
            domain="crypto",
            metadata={"forecast_prob": 1.0 - model_prob},  # directional stamps pre-flip
        )

    ensemble = SignalEnsembleStrategy(
        [_Child("a", [_child_sig(0.7)]), _Child("b", [_child_sig(0.6)])]
    )
    combined = await ensemble.on_market_data("KXBTC-26JUN0508-B62000", None)
    assert len(combined) == 1
    sig = combined[0]
    assert sig.strategy == "signal_ensemble"
    assert sig.side == Side.NO
    assert sig.metadata["forecast_prob"] == pytest.approx(1.0 - sig.model_prob)

    db = _FakeLedgerDb()
    lt = _make_trader(db)
    lt._record_alpha_prediction(sig)

    assert len(db.rows) == 1
    row = db.rows[0]
    assert row["side"] == "no"
    # The keystone assertion: the ledger row carries P(YES) = 1 - 0.65 = 0.35,
    # not the blended bet-side confidence 0.65.
    assert row["predicted_prob"] == pytest.approx(0.35)
    assert row["predicted_prob"] == pytest.approx(1.0 - sig.model_prob)


# ── Producer-side game-start guard (PR-C) ────────────────────────────────────

# KXMLBGAME-26JUL121410LAAMIN → 2026-07-12 14:10 ET (EDT) = 18:10 UTC first pitch.
_MLB_GAME = "KXMLBGAME-26JUL121410LAAMIN"


def _mlb_trader(db):
    return _make_trader(
        db,
        tournament_model_id="",
        production_model_id="mlb_v1",
        model_cache={"mlb_v1": (1, "models/mlb_v1")},
        ledger_domain="mlb",
    )


def test_game_start_guard_scope_is_mlb_nfl_nhl():
    # All three sports resolvers now exist; a further sport must add both a set entry
    # AND a resolver branch (the else-branch error net catches a half-wiring).
    assert _GAME_START_GUARDED_DOMAINS == frozenset({"mlb", "nfl", "nhl"})


def test_pregame_mlb_prediction_is_recorded():
    db = _FakeLedgerDb()
    lt = _mlb_trader(db)
    # predicted 12:00 UTC, well before the 18:10 UTC first pitch → genuine forecast
    lt._record_alpha_prediction(
        _sig(_MLB_GAME, domain="mlb", created=datetime(2026, 7, 12, 12, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 1
    assert not lt._record_skipped_game_started


def test_post_start_mlb_prediction_is_dropped():
    db = _FakeLedgerDb()
    lt = _mlb_trader(db)
    # predicted 19:00 UTC, AFTER the 18:10 UTC first pitch → lookahead, dropped
    lt._record_alpha_prediction(
        _sig(_MLB_GAME, domain="mlb", created=datetime(2026, 7, 12, 19, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 0
    assert lt._record_skipped_game_started["mlb"] == 1
    # not added to _forecast_seen (never recorded) → would re-skip next cycle
    assert _MLB_GAME not in lt._forecast_seen


def test_unparseable_ticker_fails_closed():
    db = _FakeLedgerDb()
    lt = _mlb_trader(db)
    lt._record_alpha_prediction(
        _sig("GARBAGE-TICKER", domain="mlb", created=datetime(2026, 7, 12, 12, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 0  # fail-closed: unresolvable start → skip, not record
    assert lt._record_skipped_no_game_start["mlb"] == 1


def test_game_start_resolution_is_cached():
    db = _FakeLedgerDb()
    lt = _mlb_trader(db)
    lt._record_alpha_prediction(
        _sig(_MLB_GAME, domain="mlb", created=datetime(2026, 7, 12, 19, 0, tzinfo=UTC))
    )
    assert ("mlb", _MLB_GAME) in lt._game_start_cache
    assert lt._game_start_cache[("mlb", _MLB_GAME)] == datetime(2026, 7, 12, 18, 10, tzinfo=UTC)


def test_game_start_cache_key_is_domain_scoped():
    # Same contract_id under two domains must NOT collide: mlb resolves to a real
    # start, a domain with no resolver (nhl) resolves to None (fail-closed). Guards
    # the nhl-join future where a colliding id would otherwise poison the cache.
    lt = _mlb_trader(_FakeLedgerDb())
    assert lt._resolve_game_start_utc("mlb", _MLB_GAME) == datetime(2026, 7, 12, 18, 10, tzinfo=UTC)
    # "nba" has no resolver branch → None (else-branch), and it does not clobber the
    # cached mlb value under the same contract_id.
    assert lt._resolve_game_start_utc("nba", _MLB_GAME) is None
    assert lt._game_start_cache[("mlb", _MLB_GAME)] is not None
    assert lt._game_start_cache[("nba", _MLB_GAME)] is None


def test_missing_resolver_fails_closed(caplog):
    # A domain added to the guarded set before its resolver lands must LOUDLY
    # fail-closed (log an error + return None), never silently drop records.
    lt = _mlb_trader(_FakeLedgerDb())
    with caplog.at_level("ERROR"):
        assert lt._resolve_game_start_utc("nba", "KXNBAGAME-FAKE") is None
    assert "no resolver" in caplog.text


# ── NFL game-start guard (PR-C2): kickoff via games.kickoff DB lookup ─────────

# KXNFLGAME-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}: KC @ BAL on 2026-09-08 (date-only ticker).
_NFL_GAME = "KXNFLGAME-26SEP08KCBAL-KC"
# A late (MNF-style) kickoff: 2026-09-08 20:20 ET rolls into 2026-09-09 00:20 UTC —
# the ±1-day window is what lets the ET ticker date still match this UTC kickoff::date.
_NFL_KICKOFF = datetime(2026, 9, 9, 0, 20, tzinfo=UTC)
# Time-robust tickers for the transient-vs-terminal boundary (which reads wall-clock):
# a far-future date is always an UPCOMING game (transient miss); a far-past date is
# always a PASSED game (terminal miss) — neither flips as the test-run date advances.
_NFL_GAME_FUTURE = "KXNFLGAME-99SEP08KCBAL-KC"  # season 2099
_NFL_GAME_PAST = "KXNFLGAME-20SEP13KCBAL-KC"  # season 2020
# A January playoff ticker: parser season = CALENDAR year (2026), but games.season is
# the SEASON-START year (2025) — the reason the SQL must NOT filter on season.
_NFL_PLAYOFF = "KXNFLGAME-26JAN18KCBUF-KC"


class _FakeNFLDb:
    """Stands in for NFLDatabase: records queries; returns (kickoff,) or None."""

    def __init__(self, kickoff: datetime | None) -> None:
        self._kickoff = kickoff
        self.queries: list[tuple[str, Any]] = []

    def fetch_one(self, query: str, params: tuple[Any, ...] | None = None):
        self.queries.append((query, params))
        return (self._kickoff,) if self._kickoff is not None else None


class _FakeRegistry:
    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin

    def get_plugin_by_name(self, name: str) -> Any:
        return self._plugin if name == "nfl" else None


def _nfl_trader(ledger_db, *, kickoff: datetime | None = _NFL_KICKOFF, wired: bool = True):
    lt = _make_trader(
        ledger_db,
        tournament_model_id="",
        production_model_id="nfl_v4",
        model_cache={"nfl_v4": (1, "models/nfl_v4")},
        ledger_domain="nfl",
    )
    nfl_db = _FakeNFLDb(kickoff)
    plugin = SimpleNamespace(_db=nfl_db) if wired else SimpleNamespace(_db=None)
    lt._domain_registry = _FakeRegistry(plugin)
    lt._nfl_db = nfl_db  # test handle for query-count assertions
    return lt


def test_pregame_nfl_prediction_is_recorded():
    db = _FakeLedgerDb()
    lt = _nfl_trader(db)
    # predicted a week before the 2026-09-09 00:20 UTC kickoff → genuine forecast
    lt._record_alpha_prediction(
        _sig(_NFL_GAME, domain="nfl", created=datetime(2026, 9, 1, 12, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 1
    assert not lt._record_skipped_game_started


def test_post_start_nfl_prediction_is_dropped():
    db = _FakeLedgerDb()
    lt = _nfl_trader(db)
    # predicted AFTER kickoff → lookahead, dropped
    lt._record_alpha_prediction(
        _sig(_NFL_GAME, domain="nfl", created=datetime(2026, 9, 9, 1, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 0
    assert lt._record_skipped_game_started["nfl"] == 1
    assert _NFL_GAME not in lt._forecast_seen


def test_resolved_nfl_kickoff_is_cached_not_requeried():
    lt = _nfl_trader(_FakeLedgerDb())
    assert lt._resolve_game_start_utc("nfl", _NFL_GAME) == _NFL_KICKOFF
    assert lt._game_start_cache[("nfl", _NFL_GAME)] == _NFL_KICKOFF
    # second resolve hits the cache — the DB is queried exactly once
    assert lt._resolve_game_start_utc("nfl", _NFL_GAME) == _NFL_KICKOFF
    assert len(lt._nfl_db.queries) == 1


def test_nfl_upcoming_game_not_ingested_is_transient_not_cached():
    # An UPCOMING game with no row in `games` yet is a TRANSIENT miss: fail-closed for
    # now but NOT cached, so the guard re-queries and records once the schedule lands.
    db = _FakeLedgerDb()
    lt = _nfl_trader(db, kickoff=None)
    lt._record_alpha_prediction(
        _sig(_NFL_GAME_FUTURE, domain="nfl", created=datetime(2026, 9, 1, 12, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 0  # fail-closed
    assert lt._record_skipped_no_game_start["nfl"] == 1
    assert ("nfl", _NFL_GAME_FUTURE) not in lt._game_start_cache  # NOT poisoned
    # a subsequent resolve re-queries the DB rather than returning a cached None
    lt._resolve_game_start_utc("nfl", _NFL_GAME_FUTURE)
    assert len(lt._nfl_db.queries) == 2


def test_nfl_past_missing_game_is_terminal_and_cached():
    # A game whose date has already passed but is still absent from `games` can never
    # become a valid pre-game forecast → TERMINAL: cache the None so re-queries stop.
    lt = _nfl_trader(_FakeLedgerDb(), kickoff=None)
    assert lt._resolve_game_start_utc("nfl", _NFL_GAME_PAST) is None
    assert ("nfl", _NFL_GAME_PAST) in lt._game_start_cache  # bounded: cached terminal
    # a second resolve hits the cache — no unbounded re-querying of a dead contract
    lt._resolve_game_start_utc("nfl", _NFL_GAME_PAST)
    assert len(lt._nfl_db.queries) == 1


def test_nfl_query_omits_season_filter_for_playoffs():
    # games.season is the season-START year (Jan playoff → prior year) while the ticker
    # year is the game's calendar year, so the SQL must NOT filter on season or every
    # playoff forecast is dropped. Assert the emitted query carries no season predicate.
    lt = _nfl_trader(_FakeLedgerDb())
    lt._resolve_game_start_utc("nfl", _NFL_PLAYOFF)
    query = lt._nfl_db.queries[0][0]
    assert "season" not in query.lower()
    assert "home_team = %s" in query and "away_team = %s" in query


def test_nfl_no_db_wired_is_transient_and_warns_once():
    # No NFL DB available (registry/plugin/_db None) is transient (never cached) and
    # LOUD — but only once, since it's a global wiring condition, not per-contract.
    lt = _nfl_trader(_FakeLedgerDb(), wired=False)
    assert lt._resolve_game_start_utc("nfl", _NFL_GAME) is None
    assert ("nfl", _NFL_GAME) not in lt._game_start_cache
    assert lt._nfl_db_missing_warned is True


def test_nfl_db_missing_warn_rearms_when_db_returns():
    # A mid-run DB outage that later recovers must be able to re-alert: the one-shot
    # warn flag is re-armed whenever a DB handle is present again.
    lt = _nfl_trader(_FakeLedgerDb())  # wired
    lt._nfl_db_missing_warned = True  # simulate a prior outage having already warned
    lt._resolve_game_start_utc("nfl", _NFL_GAME)  # DB present this call
    assert lt._nfl_db_missing_warned is False  # re-armed for a future outage


def test_nfl_unparseable_ticker_is_terminal_and_cached():
    # An unparseable NFL ticker can never map to a game → terminal fail-closed, cached.
    lt = _nfl_trader(_FakeLedgerDb())
    assert lt._resolve_game_start_utc("nfl", "KXNFLGAME-FAKE") is None
    assert lt._game_start_cache[("nfl", "KXNFLGAME-FAKE")] is None
    # parse failed before any DB call
    assert len(lt._nfl_db.queries) == 0


# ── NFL season futures: NOT a game, so the lookahead guard is inapplicable ────

# The legacy season-long shape (6,265 open ledger rows as of 2026-08-01). It parses
# to contract_type="win" with a FABRICATED home_team=<team>/away_team="" and carries
# no date at all — so the kickoff lookup can never succeed for it, by construction.
_NFL_SEASON_FUTURE = "KXNFL-26-WIN-KC"
# A dateless shape that IS a real game: the guard must still fail CLOSED here.
_NFL_DATELESS_GAME = "KXNFL-26-SPREAD-KC-BAL-3.5"


def test_nfl_season_future_is_recorded_not_dropped():
    # THE structural blocker: a season future has no kickoff BY DEFINITION, but the
    # guard treated "no start" as a failed lookup and fail-closed every such
    # prediction forever — nfl recorded 0 rows for the whole KXNFL-% class.
    db = _FakeLedgerDb()
    lt = _nfl_trader(db)
    lt._record_alpha_prediction(
        _sig(_NFL_SEASON_FUTURE, domain="nfl", created=datetime(2026, 7, 8, 12, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 1
    assert not lt._record_skipped_no_game_start
    assert not lt._record_skipped_game_started


def test_nfl_season_future_never_queries_the_kickoff_table():
    # A non-game must not cost a DB round-trip per contract per cycle.
    lt = _nfl_trader(_FakeLedgerDb())
    assert lt._resolve_game_start_utc("nfl", _NFL_SEASON_FUTURE) is NOT_A_GAME
    assert len(lt._nfl_db.queries) == 0


def test_nfl_not_a_game_is_terminal_and_cached():
    lt = _nfl_trader(_FakeLedgerDb())
    lt._resolve_game_start_utc("nfl", _NFL_SEASON_FUTURE)
    assert lt._game_start_cache[("nfl", _NFL_SEASON_FUTURE)] is NOT_A_GAME


def test_nfl_futures_ticker_is_also_not_a_game():
    # Super Bowl / conference / division / MVP markets are the same class.
    lt = _nfl_trader(_FakeLedgerDb())
    for cid in ("KXSB-26-KC", "KXAFC-26-KC", "KXNFLDIV-26-AFCWEST-KC", "KXNFLMVP-26-mahomes"):
        assert lt._resolve_game_start_utc("nfl", cid) is NOT_A_GAME, cid


def test_nfl_dateless_real_game_still_fails_closed():
    # The discrimination that makes the sentinel safe: a SPREAD contract IS a game
    # whose start we merely cannot look up, so it must stay fail-closed (None) —
    # widening the sentinel to "anything without a date" would re-admit lookahead.
    db = _FakeLedgerDb()
    lt = _nfl_trader(db)
    assert lt._resolve_game_start_utc("nfl", _NFL_DATELESS_GAME) is None
    lt._record_alpha_prediction(
        _sig(_NFL_DATELESS_GAME, domain="nfl", created=datetime(2026, 9, 1, 12, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 0
    assert lt._record_skipped_no_game_start["nfl"] == 1


def test_unparseable_nfl_ticker_is_not_treated_as_a_non_game():
    # An unparseable ticker has NO class, so it can't be proven a non-game →
    # fail-closed, exactly as before.
    lt = _nfl_trader(_FakeLedgerDb())
    assert lt._resolve_game_start_utc("nfl", "KXNFLGAME-FAKE") is None


# ── NHL game-start guard: start via nhl_games.game_start_utc (fetch_dataframe) ──

_NHL_GAME = "KXNHLGAME-26OCT07BOSTOR-BOS"  # BOS @ TOR, 2026-10-07
_NHL_START = datetime(2026, 10, 8, 0, 0, tzinfo=UTC)  # late puck drop → next UTC day
_NHL_GAME_FUTURE = "KXNHLGAME-99OCT07BOSTOR-BOS"  # always upcoming
_NHL_GAME_PAST = "KXNHLGAME-20OCT07BOSTOR-BOS"  # always past


class _FakeNHLDb:
    """Stands in for NHLDatabase.fetch_dataframe (the NHL read seam): records queries;
    returns a 1-row frame with game_start_utc, or an empty frame when unset."""

    def __init__(self, start: datetime | None) -> None:
        self._start = start
        self.queries: list[tuple[str, Any]] = []

    def fetch_dataframe(self, query: str, params: tuple[Any, ...] | None = None):
        self.queries.append((query, params))
        if self._start is None:
            return pd.DataFrame({"game_start_utc": []})
        return pd.DataFrame({"game_start_utc": [pd.Timestamp(self._start)]})


class _FakeNHLRegistry:
    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin

    def get_plugin_by_name(self, name: str) -> Any:
        return self._plugin if name == "nhl" else None


def _nhl_trader(ledger_db, *, start: datetime | None = _NHL_START, wired: bool = True):
    lt = _make_trader(
        ledger_db,
        tournament_model_id="",
        production_model_id="nhl_v1",
        model_cache={"nhl_v1": (1, "models/nhl_v1")},
        ledger_domain="nhl",
    )
    nhl_db = _FakeNHLDb(start)
    plugin = SimpleNamespace(_db=nhl_db) if wired else SimpleNamespace(_db=None)
    lt._domain_registry = _FakeNHLRegistry(plugin)
    lt._nhl_db = nhl_db  # test handle for query-count assertions
    return lt


def test_pregame_nhl_prediction_is_recorded():
    db = _FakeLedgerDb()
    lt = _nhl_trader(db)
    lt._record_alpha_prediction(
        _sig(_NHL_GAME, domain="nhl", created=datetime(2026, 10, 1, 12, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 1
    assert not lt._record_skipped_game_started


def test_post_start_nhl_prediction_is_dropped():
    db = _FakeLedgerDb()
    lt = _nhl_trader(db)
    lt._record_alpha_prediction(
        _sig(_NHL_GAME, domain="nhl", created=datetime(2026, 10, 8, 1, 0, tzinfo=UTC))
    )
    assert len(db.rows) == 0
    assert lt._record_skipped_game_started["nhl"] == 1
    assert _NHL_GAME not in lt._forecast_seen


def test_resolved_nhl_start_pandas_timestamp_becomes_datetime_and_is_cached():
    lt = _nhl_trader(_FakeLedgerDb())
    # fetch_dataframe returns a pandas Timestamp → coerced to a tz-aware datetime.
    assert lt._resolve_game_start_utc("nhl", _NHL_GAME) == _NHL_START
    assert lt._game_start_cache[("nhl", _NHL_GAME)] == _NHL_START
    lt._resolve_game_start_utc("nhl", _NHL_GAME)
    assert len(lt._nhl_db.queries) == 1  # cached: the DB is queried exactly once


def test_nhl_upcoming_not_ingested_is_transient_not_cached():
    lt = _nhl_trader(_FakeLedgerDb(), start=None)
    assert lt._resolve_game_start_utc("nhl", _NHL_GAME_FUTURE) is None
    assert ("nhl", _NHL_GAME_FUTURE) not in lt._game_start_cache  # NOT poisoned
    lt._resolve_game_start_utc("nhl", _NHL_GAME_FUTURE)
    assert len(lt._nhl_db.queries) == 2  # re-queried until the schedule lands


def test_nhl_past_missing_is_terminal_and_cached():
    lt = _nhl_trader(_FakeLedgerDb(), start=None)
    assert lt._resolve_game_start_utc("nhl", _NHL_GAME_PAST) is None
    assert ("nhl", _NHL_GAME_PAST) in lt._game_start_cache  # bounded: cached terminal


def test_nhl_no_db_wired_is_transient_and_warns_once():
    lt = _nhl_trader(_FakeLedgerDb(), wired=False)
    assert lt._resolve_game_start_utc("nhl", _NHL_GAME) is None
    assert ("nhl", _NHL_GAME) not in lt._game_start_cache
    assert lt._nhl_db_missing_warned is True


def test_nhl_nat_row_is_treated_as_missing_not_a_crash():
    # A NULL that ever slips the SQL filter arrives from pandas as NaT (NaT is NOT
    # None), so `is None` alone would let it reach .to_pydatetime() and misbehave;
    # pd.isna catches it → transient miss, no crash.
    lt = _nhl_trader(_FakeLedgerDb(), start=pd.NaT)
    assert lt._resolve_game_start_utc("nhl", _NHL_GAME_FUTURE) is None
    assert ("nhl", _NHL_GAME_FUTURE) not in lt._game_start_cache  # transient, not cached


def test_nhl_query_orders_by_date_proximity_not_earliest_start():
    # NHL runs same-venue back-to-backs, so two rows for one (home, away) can fall in
    # the ±1-day window; the query must pick the CLOSEST date, not the earliest start
    # (earliest-wins would resolve the wrong night and false-drop the second game).
    lt = _nhl_trader(_FakeLedgerDb())
    lt._resolve_game_start_utc("nhl", _NHL_GAME)
    query = lt._nhl_db.queries[0][0]
    assert "ABS(game_date" in query
