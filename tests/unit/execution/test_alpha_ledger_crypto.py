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


def test_ledger_domains_admits_nfl_and_crypto_only():
    assert _LEDGER_DOMAINS == frozenset({"nfl", "crypto"})
    assert "mlb" not in _LEDGER_DOMAINS
    assert "weather" not in _LEDGER_DOMAINS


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


def _make_trader(db: _FakeLedgerDb) -> LiveTrader:
    """A LiveTrader with only the attributes _record_alpha_prediction reads."""
    lt = LiveTrader.__new__(LiveTrader)
    lt._config = SimpleNamespace(tournament_model_id="crypto_v16b", tournament_variant="")
    # Pre-seed the model-identity cache so the registry is never queried.
    lt._alpha_model_cache = {"crypto_v16b": (1, "models/crypto_v16b")}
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
    lt._record_alpha_prediction(_sig("KXMLB-26-NYY", domain="mlb"))
    assert db.rows == []  # mlb is not in _LEDGER_DOMAINS → no row
