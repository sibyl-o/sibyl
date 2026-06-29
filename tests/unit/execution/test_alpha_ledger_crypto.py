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
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sibyl.execution.live_trader import (
    _LEDGER_DOMAINS,
    LiveTrader,
    _crypto_horizon_bucket,
    _crypto_scalar_bracket_fields,
)
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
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


# ── Gate constant ───────────────────────────────────────────────────────────


def test_ledger_domains_admits_nfl_crypto_and_mlb():
    assert _LEDGER_DOMAINS == frozenset({"nfl", "crypto", "mlb"})
    # PR-3b adds mlb (binary, same-day settle). nhl (offseason), weather
    # (cumulative-ladder false-precision), economics (mixed geometry) stay dark.
    assert "mlb" in _LEDGER_DOMAINS
    assert "weather" not in _LEDGER_DOMAINS
    assert "nhl" not in _LEDGER_DOMAINS
    assert "economics" not in _LEDGER_DOMAINS


# ── Geometry extraction ─────────────────────────────────────────────────────


def test_scalar_bracket_fields_below_tail():
    event_ticker, st, floor, cap = _crypto_scalar_bracket_fields(_sig("KXBTC-26JUN0508-B62000"))
    assert event_ticker == "KXBTC-26JUN0508"
    assert st == "less"  # a below tail
    assert floor is None
    assert cap == 62000.0


def test_scalar_bracket_fields_above_tail():
    event_ticker, st, floor, cap = _crypto_scalar_bracket_fields(_sig("KXBTC-26JUN0508-T62000"))
    assert event_ticker == "KXBTC-26JUN0508"
    assert st == "greater"
    assert floor == 62000.0
    assert cap is None


def test_horizon_bucket_is_real_not_constant():
    # Decision 09:00 UTC, expiry 12:00 UTC (8AM ET June 5 = EDT) → 3h → "1-4h".
    sig = _sig("KXBTC-26JUN0508-T62000", created=datetime(2026, 6, 5, 9, 0, tzinfo=UTC))
    assert _crypto_horizon_bucket(sig) == "1-4h"
    # An unparseable expiry falls back to "unknown" (never a fabricated constant).
    assert _crypto_horizon_bucket(_sig("KXBTC-GENERIC")) == "unknown"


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
    return lt


def test_record_alpha_prediction_stamps_crypto_geometry_regime_horizon():
    db = _FakeLedgerDb()
    lt = _make_trader(db)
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


def test_record_alpha_prediction_skips_non_ledger_domain():
    db = _FakeLedgerDb()
    lt = _make_trader(db)
    # economics is still dark (mixed geometry — deferred); the gate drops it.
    lt._record_alpha_prediction(_sig("KXFEDDECISION-26MAR-H0", domain="economics"))
    assert db.rows == []  # economics is not in _LEDGER_DOMAINS → no row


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
    sig = _sig("KXMLBGAME-26JUN302140LAASEA-LAA", domain="mlb")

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
    sig = _sig("KXMLBGAME-26JUN302140LAASEA-LAA", domain="")  # empty domain!

    lt._record_alpha_prediction(sig)

    assert len(db.rows) == 1
    row = db.rows[0]
    assert row["domain"] == "mlb"  # resolved from the process domain, not ""
    assert row["model_id"] == "mlb_v1"
    # Stamped back onto the signal so the registry + SettlementEvent carry it too.
    assert sig.domain == "mlb"
