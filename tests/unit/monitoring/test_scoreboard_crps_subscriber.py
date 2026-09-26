"""End-to-end tests for the ADR-021 #52-weather ScoreboardSubscriber CRPS branch.

Mirrors ``test_scoreboard_crypto_subscriber.py`` but for the cumulative-threshold-
ladder / event-level CRPS path: record a 3-leg daily-high ladder, settle every leg
(stamping the true observed value — DECISION 1), drive the subscriber, and assert it
persists a ``metric_kind='crps'`` ``model_performance_series`` row carrying the new
``metric`` discriminator + ``crps`` columns, plus the ``data/weather/rolling_ic.jsonl``
sidecar. DB-free via a ``WeatherLedgerFakeDb`` modelling the ledger INSERT/UPDATE, the
CRPS SELECT, and the series INSERT in memory.

The branch is INERT by default (``crps_domains=()``); these tests opt weather in via an
explicit config — exactly the one-line flip an operator makes to activate it.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id
from sibyl.learning.alpha_event_ledger import AlphaEventLedger, mint_signal_provenance
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.monitoring.scoreboard import ScoreboardConfig, ScoreboardSubscriber
from sibyl.trading.signal import Signal

_MODEL_ID = "weather_v2"
_VERSION = 1


class WeatherLedgerFakeDb:
    """In-memory alpha_event_ledger + model_performance_series + CRPS SELECT."""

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
        self.ledger: dict[str, dict[str, Any]] = {}  # prediction_id → row
        self.series: list[dict[str, Any]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        params = params or ()
        q = query.lstrip()
        if q.startswith("INSERT INTO alpha_event_ledger"):
            cols = [
                c.strip()
                for c in re.search(r"\((.*?)\)\s*VALUES", query, re.DOTALL).group(1).split(",")
            ]
            row = dict(zip(cols, params, strict=True))
            row.setdefault("settled_at", None)
            key = (row["model_id"], row["model_version"], row["contract_id"], row["predicted_at"])
            if "ON CONFLICT" in query and any(
                (r["model_id"], r["model_version"], r["contract_id"], r["predicted_at"]) == key
                for r in self.ledger.values()
            ):
                return
            self.ledger[row["prediction_id"]] = row
            return
        if q.startswith("INSERT INTO model_performance_series"):
            cols = [
                c.strip()
                for c in re.search(r"\((.*?)\)\s*VALUES", query, re.DOTALL).group(1).split(",")
            ]
            self.series.append(dict(zip(cols, params, strict=True)))
            return
        raise AssertionError(f"unexpected execute: {query}")

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> tuple[Any, ...] | None:
        params = params or ()
        q = query.strip()
        if q.startswith("UPDATE alpha_event_ledger") and "WHERE prediction_id=%s" in q:
            _n = len(self._SETTLE_COLS)
            settle = dict(zip(self._SETTLE_COLS, params[:_n], strict=True))
            pid = params[_n]
            row = self.ledger.get(pid)
            if row is not None and row.get("settled_at") is None:
                row.update(settle)
                return (pid,)
            return None
        raise AssertionError(f"unexpected execute_returning: {q}")

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        params = params or ()
        assert "FROM alpha_event_ledger" in query
        # The CRPS select carries realized_value + aliases event_ticker.
        assert "realized_value" in query and "scalar_bracket_event_id" in query
        model_id, model_version, domain = params[0], params[1], params[2]
        # Mirror the inner subquery: events with >=1 settled leg are in scope; the
        # outer pulls ALL legs (settled + open) so the completeness gate can wait for
        # the whole ladder.
        resolving = {
            row.get("event_ticker")
            for row in self.ledger.values()
            if row.get("settled_at") is not None
            and row["model_id"] == model_id
            and row["model_version"] == model_version
            and row.get("domain") == domain
        }
        out: list[dict[str, Any]] = []
        for row in self.ledger.values():
            if bool(row.get("is_backtest")):
                continue
            if row["model_id"] != model_id or row["model_version"] != model_version:
                continue
            if row.get("domain") != domain or row.get("event_ticker") not in resolving:
                continue
            out.append(
                {
                    "predicted_prob": row.get("predicted_prob"),
                    "outcome": row.get("outcome"),
                    "contract_id": row.get("contract_id"),
                    "predicted_at": row.get("predicted_at"),
                    "settled_at": row.get("settled_at"),
                    "horizon_bucket": row.get("horizon_bucket"),
                    "realized_value": row.get("realized_value"),
                    "scalar_bracket_event_id": row.get("event_ticker"),  # SELECT alias
                }
            )
        out.sort(key=lambda r: (r["settled_at"] is None, r["settled_at"] or datetime.min))
        return out


# A real Kalshi daily-high event: a `less` tail, disjoint intervals, a `greater` tail.
# Fetched from the venue 2026-09-18 — see KXHIGHCHI-26SEP18. The previous fixture was
# T75/T79/T83, a pure threshold ladder with no intervals, which does not exist: across all
# 360 weather events in the ledger, on all five stations, 100% carry intervals and not one
# is a pure-T ladder.
#
# Masses: P(Y<70)=0.10, P([70,71])=0.20, P([72,73])=0.60, P(Y>73)=0.10. The high landed in
# [72,73], so that is the single cell that settled YES.
def _ladder() -> list[tuple[str, float, bool]]:
    return [
        ("KXHIGHNY-26JUN29-T70", 0.10, False),
        ("KXHIGHNY-26JUN29-B70.5", 0.20, False),
        ("KXHIGHNY-26JUN29-B72.5", 0.60, True),
        ("KXHIGHNY-26JUN29-T73", 0.10, False),
    ]


def _signal(cid: str, prob: float) -> Signal:
    sig = Signal(
        contract_id=cid,
        side=Side.YES,
        quantity=10,
        price_cents=round(prob * 100),
        edge_cents=0,
        model_prob=prob,
        confidence=0.8,
        strategy="directional",
        domain="weather",
        metadata={},
    )
    mint_signal_provenance(sig, model_id=_MODEL_ID, model_version=_VERSION, regime_id="1")
    return sig


def _settlement(sig: Signal, *, outcome: bool, realized: float) -> SettlementEvent:
    m = sig.metadata
    return SettlementEvent(
        contract_id=sig.contract_id,
        predicted_prob=sig.model_prob,
        outcome=outcome,
        realized_pnl_cents=0,
        side=sig.side.value,
        domain="weather",
        settled_at=datetime.now(UTC),
        prediction_id=m.get("prediction_id"),
        model_id=m.get("model_id"),
        model_version=m.get("model_version"),
        opened_at=sig.created_at,
        regime_id=m.get("regime_id"),
        cost_cents=None,
        realized_value=realized,  # DECISION 1: the true observed high temp
    )


def _drive(
    db: WeatherLedgerFakeDb, cfg: ScoreboardConfig, *, health_ledger: object = None
) -> ScoreboardSubscriber:
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg, ledger=health_ledger)
    sigs: dict[str, Signal] = {}
    # Phase 1 — record the whole ladder at decision time.
    for cid, prob, _outcome in _ladder():
        sig = _signal(cid, prob)
        sigs[cid] = sig
        ledger.record_prediction(
            sig,
            market_price_cents=sig.price_cents,
            event_ticker=scalar_bracket_event_id(cid),
            horizon_bucket="all",
        )
    # Phase 2 — settle each leg one-by-one; the LAST completes the event → scores.
    for cid, _prob, outcome in _ladder():
        ev = _settlement(sigs[cid], outcome=outcome, realized=80.5)
        ledger.mark_settled(ev)
        scoreboard.on_settlement(ev)
    return scoreboard


def test_crps_branch_persists_a_crps_series_row(tmp_path):
    db = WeatherLedgerFakeDb()
    cfg = ScoreboardConfig(crps_domains=("weather",), data_root=tmp_path)
    _drive(db, cfg)

    # Exactly ONE series row, written when the ladder completed (not once per leg).
    assert len(db.series) == 1
    row = db.series[0]
    assert row["domain"] == "weather"
    assert row["metric"] == "daily_high"  # the per-metric natural-key discriminator
    assert row["metric_kind"] == "crps"
    assert row["model_id"] == _MODEL_ID
    assert row["n_events"] == 1
    assert row["crps"] is not None and float(row["crps"]) >= 0.0
    assert row["rank_ic"] is None  # a CDF forecast has no single IC

    # Sidecar mirrors the headline to data/weather/rolling_ic.jsonl.
    sidecar = tmp_path / "weather" / "rolling_ic.jsonl"
    assert sidecar.exists()
    rec = json.loads(sidecar.read_text().splitlines()[-1])
    assert rec["metric_kind"] == "crps"
    assert rec["metric"] == "daily_high"
    assert rec["units"] == "degrees"
    assert rec["rank_ic"] is None
    # The explicit realized value was used (DECISION 1) — no boundary fallback.
    assert rec["health"]["n_explicit_y"] == 1
    assert rec["health"]["n_fallback_y"] == 0


def test_crps_health_exports_the_ledger_miss_split(tmp_path):
    """#2357: the PERSISTED CRPS line's health carries all three ledger counters: skipped
    predictions, genuine misses, and the settlements that carried no identity at all. Three
    distinct values, so a key that read the wrong counter could not pass."""
    from types import SimpleNamespace

    db = WeatherLedgerFakeDb()
    cfg = ScoreboardConfig(crps_domains=("weather",), data_root=tmp_path)
    counters = SimpleNamespace(
        skipped_missing_identity=1, unmatched_settlements=2, unmatched_no_identity=5
    )
    _drive(db, cfg, health_ledger=counters)
    rec = json.loads((tmp_path / "weather" / "rolling_ic.jsonl").read_text().splitlines()[-1])
    assert rec["health"]["ledger_skipped_missing_identity"] == 1
    assert rec["health"]["ledger_unmatched_settlements"] == 2
    assert rec["health"]["ledger_unmatched_no_identity"] == 5


def test_crps_branch_inert_when_weather_not_in_crps_domains(tmp_path):
    # With weather explicitly OUT of crps_domains the branch is never reached — proves
    # routing (not some incidental gate) is what activates it. (The default now DOES
    # route weather; see test_crps_branch_persists_a_crps_series_row.)
    db = WeatherLedgerFakeDb()
    cfg = ScoreboardConfig(crps_domains=(), data_root=tmp_path)
    sub = _drive(db, cfg)
    assert db.series == []
    assert sub.computed == 0


def test_bounded_set_evicts_fifo_and_preserves_membership():
    # The subscriber's dedup sets (_seen / _scored_events) are bounded so a long-running
    # process stays flat in memory; the DB upsert is the real idempotency backstop, so
    # eviction only risks a harmless redundant recompute (panel review 2026-06-29).
    from sibyl.monitoring.scoreboard import _BoundedSet

    s = _BoundedSet(max_size=3)
    s.update(["a", "b", "c"])
    assert "a" in s and "c" in s and len(s) == 3
    s.add("d")  # over cap → evict the oldest ("a")
    assert "a" not in s
    assert all(k in s for k in ("b", "c", "d")) and len(s) == 3
    # Re-adding an existing key refreshes recency (it must not grow or mis-evict).
    s.add("b")  # order: c, d, b
    s.add("e")  # evict oldest ("c"), not "b"
    assert "c" not in s
    assert "b" in s and "e" in s and len(s) == 3


# ── Observability: a fetched-but-zero-scored cohort must NOT be silent ────────
# (2026-07-13) Weather sat at "settled but unscored" for 355 events with no
# visible reason because the health counters were only logged after the persist
# that n_events==0 never reaches. This asserts the pre-return warning fires and
# names the incoherence — the real live root cause (model emits a non-monotone
# exceedance CDF, e.g. P(high>93.5) > P(high>91.5)).


def _incoherent_ladder() -> list[tuple[str, float, bool]]:
    # An UNSCOREABLE event, kept because this test is about the scoreboard logging its
    # health rather than failing silently — not about any particular rejection reason.
    #
    # It is now rejected because a pure-T ladder has no intervals to place its tails
    # against, so neither `T` can be identified as the `less` or the `greater` end. Under
    # the old threshold-ladder reading it was rejected for non-monotonicity instead; that
    # rejection mode no longer exists, because exceedance is a cumulative sum over the
    # partition and is therefore monotone by construction.
    return [
        ("KXHIGHNY-26JUN29-T75", 0.30, True),
        ("KXHIGHNY-26JUN29-T79", 0.80, True),
        ("KXHIGHNY-26JUN29-T83", 0.10, False),
    ]


def test_crps_zero_scored_cohort_logs_health_not_silent(tmp_path, caplog):
    import logging

    db = WeatherLedgerFakeDb()
    cfg = ScoreboardConfig(crps_domains=("weather",), data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    sigs: dict[str, Signal] = {}
    for cid, prob, _o in _incoherent_ladder():
        sig = _signal(cid, prob)
        sigs[cid] = sig
        ledger.record_prediction(
            sig,
            market_price_cents=sig.price_cents,
            event_ticker=scalar_bracket_event_id(cid),
            horizon_bucket="all",
        )
    with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.scoreboard"):
        for cid, _prob, outcome in _incoherent_ladder():
            ev = _settlement(sigs[cid], outcome=outcome, realized=80.5)
            ledger.mark_settled(ev)
            scoreboard.on_settlement(ev)

    # No series row written for an incoherent (unscoreable) event.
    assert db.series == []
    # But the drop is NOT silent — a warning names the health counters.
    msgs = [r.message for r in caplog.records if "scoreboard crps" in r.message]
    assert msgs, "zero-scored crps cohort must emit a warning, not return silently"
    assert any("incoherent=" in m and "scored 0 event" in m for m in msgs)
