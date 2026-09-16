"""End-to-end tests for the ADR-021 PR-3a ScoreboardSubscriber crypto branch.

Mirrors ``test_scoreboard.py`` (NFL) but for the scalar-bracket / event-level RPS
path: record bracket predictions for two crypto events (3 ordered brackets each),
settle every bracket, drive the subscriber, and assert it persists an
``rps``-kind ``model_performance_series`` row + the ``data/crypto/rolling_ic.jsonl``
sidecar — with ``n_observations`` = EVENTS (not bracket rows), ``metric_kind='rps'``,
``rank_ic=None``, and a real RPS in [0, 1].

DB-free via a ``ScalarLedgerFakeDb`` modelling the alpha_event_ledger
INSERT/UPDATE, the scalar SELECT, and the rps series INSERT in memory.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger, mint_signal_provenance
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.monitoring.scoreboard import ScoreboardConfig, ScoreboardSubscriber
from sibyl.trading.signal import Signal

_MODEL_ID = "crypto_v16b"
_VERSION = 1


class ScalarLedgerFakeDb:
    """In-memory alpha_event_ledger + model_performance_series + scalar SELECT."""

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
        self.queries: list[str] = []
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
            _n = len(self._SETTLE_COLS)  # settle-field count (auto-tracks SET growth)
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
        self.queries.append(query)
        # Cheap partition-completeness pre-filter (2026-07-31 memory incident):
        # (event_ticker, model_id, model_version, domain) -> one aggregate row.
        if "COUNT(*) AS legs" in query:
            eid, model_id, model_version, domain = params[0], params[1], params[2], params[3]
            legs = [
                r
                for r in self.ledger.values()
                if r.get("event_ticker") == eid
                and r["model_id"] == model_id
                and r["model_version"] == model_version
                and r.get("domain") == domain
                and not bool(r.get("is_backtest"))
            ]
            return [
                {
                    "legs": len(legs),
                    "settled": sum(1 for r in legs if r.get("settled_at") is not None),
                }
            ]
        # Scalar select: (model_id, model_version, domain, model_id, model_version,
        # domain, window). We ignore the window bound; the completeness gate +
        # event grouping carry correctness on a small fixture.
        assert "floor_strike" in query and "scalar_bracket_event_id" in query
        model_id, model_version, domain = params[0], params[1], params[2]
        # Mirror the inner subquery: events with >=1 settled bracket are in scope;
        # the outer pulls ALL brackets of those events (settled AND open) so the
        # completeness gate can see an unfinished partition.
        resolving_events = {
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
            if row.get("domain") != domain:
                continue
            if row.get("event_ticker") not in resolving_events:
                continue
            out.append(
                {
                    "predicted_prob": row.get("predicted_prob"),
                    "outcome": row.get("outcome"),
                    "contract_id": row.get("contract_id"),
                    "floor_strike": row.get("floor_strike"),
                    "cap_strike": row.get("cap_strike"),
                    "strike_type": row.get("strike_type"),
                    "predicted_at": row.get("predicted_at"),
                    "settled_at": row.get("settled_at"),
                    "horizon_bucket": row.get("horizon_bucket"),
                    # Market-baseline sidecar input (migration 049). `side` rides
                    # along because market_price_cents is the TRADED-SIDE price and
                    # the converter fails closed without the polarity.
                    "side": row.get("side", "yes"),
                    "market_price_cents": row.get("market_price_cents"),
                    # The SELECT aliases event_ticker AS scalar_bracket_event_id.
                    "scalar_bracket_event_id": row.get("event_ticker"),
                }
            )
        # settled_at NULLS LAST (open rows sort after settled ones).
        out.sort(key=lambda r: (r["settled_at"] is None, r["settled_at"] or datetime.min))
        return out


# 3 ordered brackets per event: less[,100] / between[100,110] / greater[110,].
# probs [.2,.5,.3], realized = between → per-event RPS = 0.065.
def _event_brackets(
    eid_ticker: str,
) -> list[tuple[str, float, str, float | None, float | None, bool]]:
    return [
        (f"{eid_ticker}-B100", 0.2, "less", None, 100.0, False),
        (f"{eid_ticker}-B110", 0.5, "between", 100.0, 110.0, True),
        (f"{eid_ticker}-T110", 0.3, "greater", 110.0, None, False),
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
        domain="crypto",
        metadata={},
    )
    mint_signal_provenance(sig, model_id=_MODEL_ID, model_version=_VERSION, regime_id="1")
    return sig


def _settlement(sig: Signal, *, outcome: bool, st: str, floor, cap) -> SettlementEvent:
    m = sig.metadata
    return SettlementEvent(
        contract_id=sig.contract_id,
        predicted_prob=sig.model_prob,
        outcome=outcome,
        realized_pnl_cents=0,
        side=sig.side.value,
        domain="crypto",
        settled_at=datetime.now(UTC),
        strike_type=st,
        floor_strike=floor,
        cap_strike=cap,
        prediction_id=m.get("prediction_id"),
        model_id=m.get("model_id"),
        model_version=m.get("model_version"),
        opened_at=sig.created_at,
        regime_id=m.get("regime_id"),
        cost_cents=None,
    )


def _run(db: ScalarLedgerFakeDb, cfg: ScoreboardConfig, event_tickers: list[str]):
    """Production-shaped flow: the scanner RECORDS the full bracket ladder of every
    event at decision time, THEN (hours later) the brackets SETTLE one-by-one on
    the bus. Recording the whole ladder up front is what lets the completeness gate
    tell a partially-settled partition from a finished one."""
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    settlements: list[SettlementEvent] = []
    # Phase 1 — record every bracket of every event (scan time).
    for ticker in event_tickers:
        for cid, prob, st, floor, cap, outcome in _event_brackets(ticker):
            sig = _signal(cid, prob)
            ledger.record_prediction(
                sig,
                market_price_cents=sig.price_cents,
                event_ticker=scalar_bracket_event_id(cid),
                horizon_bucket="1-4h",
                strike_type=st,
                floor_strike=floor,
                cap_strike=cap,
            )
            settlements.append(_settlement(sig, outcome=outcome, st=st, floor=floor, cap=cap))
    # Phase 2 — brackets settle (resolution time).
    for ev in settlements:
        ledger.mark_settled(ev, settle_reason="forecast")  # back-fill as the SWEEP does
        scoreboard.on_settlement(ev)  # scalar branch
    return ledger, scoreboard


def test_crypto_two_events_writes_rps_series_and_sidecar(tmp_path):
    db = ScalarLedgerFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=200, data_root=tmp_path)
    _ledger, scoreboard = _run(db, cfg, ["KXBTC-26JUN0508", "KXBTC-26JUN0512"])

    # A real RPS series row landed with metric_kind='rps'.
    assert db.series, "no series row written"
    rps_rows = [r for r in db.series if r.get("metric_kind") == "rps"]
    assert rps_rows
    last = rps_rows[-1]
    assert last["metric_kind"] == "rps"
    assert int(last["n_events"]) == 2  # two complete partitions
    assert int(last["n_observations"]) == 2  # events, NOT bracket rows
    assert last["rank_ic"] is None  # degenerate for a partition
    rps_val = float(last["rps"])
    assert 0.0 <= rps_val <= 1.0
    assert rps_val == pytest.approx(0.065)

    # The crypto sidecar exists at the portal-globbed path + is RPS-shaped.
    sidecar = tmp_path / "crypto" / "rolling_ic.jsonl"
    assert sidecar.is_file()
    lines = [json.loads(line) for line in sidecar.read_text().splitlines() if line.strip()]
    sc = lines[-1]
    assert sc["metric_kind"] == "rps"
    assert sc["rps"] == pytest.approx(0.065)
    assert sc["rank_ic"] is None
    assert sc["n_observations"] == 2  # events
    assert sc["ci_metric"] == "rps"


def test_same_crypto_event_scores_each_model_and_version(tmp_path):
    """An incumbent's event memo must not suppress same-tick shadow evidence."""
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    db = ScalarLedgerFakeDb()
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=ScoreboardConfig(data_root=tmp_path))
    identities = [(_MODEL_ID, 1), (_MODEL_ID, 2), ("crypto_shadow", 1)]
    events = []
    for model_id, version in identities:
        for cid, prob, st, floor, cap, outcome in _event_brackets("KXBTC-26JUN0508"):
            sig = _signal(cid, prob)
            sig.metadata.update(model_id=model_id, model_version=version)
            ledger.record_prediction(
                sig,
                event_ticker=scalar_bracket_event_id(cid),
                strike_type=st,
                floor_strike=floor,
                cap_strike=cap,
            )
            events.append(_settlement(sig, outcome=outcome, st=st, floor=floor, cap=cap))

    for event in events:
        ledger.mark_settled(event, settle_reason="forecast")
        scoreboard.on_settlement(event)

    assert [(row["model_id"], row["model_version"]) for row in db.series] == identities
    assert scoreboard.computed == 3


def test_crypto_batch_by_event_dedup_skips_redundant_recompute(tmp_path):
    # A completed event re-delivered (replay / late co-settling bracket) must NOT
    # trigger a second scoring recompute for that event.
    db = ScalarLedgerFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    _ledger, scoreboard = _run(db, cfg, ["KXBTC-26JUN0508"])
    assert scoreboard.last_scalar_result is not None
    n_series = len(db.series)
    computed = scoreboard.computed

    # Re-deliver the (already-scored) event's last settlement: subscriber-level
    # _seen dedup or the per-event scored-set must make this a no-op.
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    sig = _signal("KXBTC-26JUN0508-T110", 0.3)
    ev = _settlement(sig, outcome=False, st="greater", floor=110.0, cap=None)
    object.__setattr__(ev, "settled_at", datetime.now(UTC) + timedelta(seconds=5))
    scoreboard.on_settlement(ev)
    assert len(db.series) == n_series
    assert scoreboard.computed == computed
    # The event memo is scoped to the scored model identity.
    assert (
        "crypto",
        _MODEL_ID,
        _VERSION,
        scalar_bracket_event_id("KXBTC-26JUN0508-T110"),
    ) in scoreboard._scored_events


def test_crypto_incomplete_event_writes_nothing(tmp_path):
    # All 3 brackets are RECORDED but only the first two SETTLE — the third stays
    # open (outcome NULL). The partition is unfinished, so the completeness gate
    # drops it: no series point, event not marked scored. (A partition must never
    # score prematurely off a settled subset.)
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    db = ScalarLedgerFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    brackets = _event_brackets("KXBTC-26JUN0508")
    sigs = []
    for cid, prob, st, floor, cap, _outcome in brackets:
        sig = _signal(cid, prob)
        ledger.record_prediction(
            sig,
            market_price_cents=sig.price_cents,
            event_ticker=scalar_bracket_event_id(cid),
            strike_type=st,
            floor_strike=floor,
            cap_strike=cap,
        )
        sigs.append(sig)
    # Settle only the first TWO brackets; the greater tail stays open.
    for sig, (cid, prob, st, floor, cap, outcome) in list(zip(sigs, brackets, strict=True))[:2]:
        ev = _settlement(sig, outcome=outcome, st=st, floor=floor, cap=cap)
        ledger.mark_settled(ev, settle_reason="forecast")
        scoreboard.on_settlement(ev)
    assert scoreboard.computed == 0
    assert db.series == []
    assert not (tmp_path / "crypto" / "rolling_ic.jsonl").is_file()


def test_crypto_not_in_binary_domains_no_double_write(tmp_path):
    # Crypto is routed via scalar_bracket_domains, NOT the binary `domains` tuple;
    # a binary compute must never run for crypto (no rank_ic/brier headline row).
    cfg = ScoreboardConfig()
    assert "crypto" not in cfg.domains
    assert "crypto" in cfg.scalar_bracket_domains


def test_crypto_same_bracket_reemissions_collapse_to_one_per_bracket(tmp_path):
    """Task #54 (scalar path): the scanner re-emits each bracket of a still-open
    event every scan cycle, minting a fresh ledger row each time (gmk observed 85
    rows for ONE bracket). compute_scalar_bracket_scoreboard already dedups to ONE
    row per (event, bracket) — the earliest predicted_at — before computing RPS;
    this locks that in so n_brackets reflects the partition width, not the
    re-emission count, and the scored probs are the decision-time ones."""
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    db = ScalarLedgerFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=100, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    base = datetime.now(UTC) - timedelta(days=1)
    ticker = "KXBTC-26JUN0508"

    # Earliest (decision-time) probs are the canonical [.2,.5,.3] fixture → RPS
    # 0.065 (realized = the `between` bracket). Each bracket is re-emitted THREE
    # times with a DRIFTING prob and a later predicted_at; only the earliest cycle
    # (cycle 0, base+0min) must survive dedup.
    earliest = {"less": 0.2, "between": 0.5, "greater": 0.3}
    drift = (0.0, 0.3, -0.1)  # cycle 0 = decision-time; 1,2 = later re-scores
    brackets = [
        ("B100", "less", None, 100.0, False),
        ("B110", "between", 100.0, 110.0, True),
        ("T110", "greater", 110.0, None, False),
    ]
    settlements: list[tuple[datetime, SettlementEvent]] = []
    for suffix, st, floor, cap, outcome in brackets:
        cid = f"{ticker}-{suffix}"
        for cycle, d in enumerate(drift):
            prob = min(max(earliest[st] + d, 0.01), 0.99)
            sig = _signal(cid, prob)
            sig.created_at = base + timedelta(minutes=cycle)  # cycle 0 is earliest
            ledger.record_prediction(
                sig,
                market_price_cents=sig.price_cents,
                event_ticker=scalar_bracket_event_id(cid),
                horizon_bucket="1-4h",
                strike_type=st,
                floor_strike=floor,
                cap_strike=cap,
            )
            settlements.append(
                (sig.created_at, _settlement(sig, outcome=outcome, st=st, floor=floor, cap=cap))
            )

    # Settle every re-emission, earliest-first (9 settled rows for 3 brackets).
    for _ts, ev in sorted(settlements, key=lambda x: x[0]):
        ledger.mark_settled(ev, settle_reason="forecast")
        scoreboard.on_settlement(ev)

    settled = [r for r in db.ledger.values() if r.get("settled_at") is not None]
    assert len(settled) == 9  # 3 brackets x 3 re-emissions, ALL settled

    res = scoreboard.last_scalar_result
    assert res is not None
    assert res.n_events == 1
    assert res.n_brackets == 3  # collapsed from 9 settled rows — one per bracket
    assert res.health["n_brackets_scored"] == 3
    # Scored on the EARLIEST probs ([.2,.5,.3], realized=between) → RPS 0.065.
    assert res.rps == pytest.approx(0.065)


def test_crypto_series_row_and_sidecar_carry_market_baseline(tmp_path):
    """Migration-049 market-relative sidecar, end-to-end: record each bracket
    with a REAL market price (10/60/30¢ — no NULL, no 50¢ placeholder), settle
    the partition, and assert the persisted series row AND the rolling_ic.jsonl
    mirror carry market_rps + rps_skill.

    Hand-computed: model [.2,.5,.3] realized=between → RPS 0.065; market
    [.1,.6,.3] → RPS 0.05; skill = 0.05 − 0.065 = −0.015 (market beat the model).
    """
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    db = ScalarLedgerFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=100, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    market_cents = {"less": 10, "between": 60, "greater": 30}
    settlements = []
    for cid, prob, st, floor, cap, outcome in _event_brackets("KXBTC-26JUN0508"):
        sig = _signal(cid, prob)
        ledger.record_prediction(
            sig,
            market_price_cents=market_cents[st],
            event_ticker=scalar_bracket_event_id(cid),
            horizon_bucket="1-4h",
            strike_type=st,
            floor_strike=floor,
            cap_strike=cap,
        )
        settlements.append(_settlement(sig, outcome=outcome, st=st, floor=floor, cap=cap))
    for ev in settlements:
        ledger.mark_settled(ev, settle_reason="forecast")
        scoreboard.on_settlement(ev)

    rps_rows = [r for r in db.series if r.get("metric_kind") == "rps"]
    assert rps_rows, "no rps series row written"
    last = rps_rows[-1]
    assert float(last["rps"]) == pytest.approx(0.065)
    assert float(last["market_rps"]) == pytest.approx(0.05)
    assert float(last["rps_skill"]) == pytest.approx(-0.015)

    sidecar = tmp_path / "crypto" / "rolling_ic.jsonl"
    assert sidecar.is_file()
    lines = [json.loads(line) for line in sidecar.read_text().splitlines() if line.strip()]
    sc = lines[-1]
    assert sc["market_rps"] == pytest.approx(0.05)
    assert sc["rps_skill"] == pytest.approx(-0.015)
    assert sc["n_market_events"] == 1
    # Portal-reader keys unchanged (the reader picks named keys; extras inert).
    assert sc["metric_kind"] == "rps"
    assert sc["rps"] == pytest.approx(0.065)


def test_crypto_50c_market_price_is_scored_end_to_end(tmp_path):
    """Inverted 2026-08-02. The fixture records market_price_cents =
    round(prob*100) = 20/50/30, so the `between` bracket sits at exactly 50¢.

    That used to make the event market-INELIGIBLE, because 50 was the paper
    daemon's "no quote". It no longer is: absence is NULL now, the fabricated 50s
    were quarantined, and a 50¢ coin-flip bracket is an ordinary — indeed the most
    tightly quoted — price. So the full subscriber path must now produce a market
    baseline for this event rather than a NULL sidecar.

    Market ladder (.20,.50,.30) and model (.20,.50,.30) are identical here, so the
    baseline equals the model RPS and the skill is exactly zero. That is a stronger
    assertion than "not None": it pins the VALUE, and zero-skill is the correct
    answer when the model has simply reproduced the market.
    """
    db = ScalarLedgerFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=100, data_root=tmp_path)
    _ledger, scoreboard = _run(db, cfg, ["KXBTC-26JUN0508"])

    res = scoreboard.last_scalar_result
    assert res is not None
    assert res.n_events == 1
    assert res.rps == pytest.approx(0.065)
    assert res.n_market_events == 1
    assert res.health["n_market_ineligible_events"] == 0
    rps_rows = [r for r in db.series if r.get("metric_kind") == "rps"]
    assert rps_rows
    last = rps_rows[-1]
    assert last["market_rps"] == pytest.approx(0.065)
    assert last["rps_skill"] == pytest.approx(0.0)


# --- 2026-07-31 heap-fragmentation incident -------------------------------------


def _expensive_reads(db: ScalarLedgerFakeDb) -> int:
    """Count full ledger reads (the ~15k-row, dict-per-row `_SCALAR_LEDGER_SELECT`)."""
    return sum(1 for q in db.queries if "floor_strike" in q)


def _prefilter_reads(db: ScalarLedgerFakeDb) -> int:
    return sum(1 for q in db.queries if "COUNT(*) AS legs" in q)


def test_incomplete_partition_does_not_trigger_the_expensive_ledger_read(tmp_path):
    """Regression cover for the 2026-07-31 memory incident.

    A scalar-bracket event is a partition: one `less` tail + N `between` brackets +
    one `greater` tail, all settling ~together. The per-event dedup only memoises
    COMPLETE events, so every leg of a still-incomplete partition used to run the
    full ~15k-row `_SCALAR_LEDGER_SELECT`, compute a scoreboard, discover the
    partition was unfinished, and discard the lot — N-1 wasted reads per N-leg event.

    Millions of short-lived small dicts fragmented the glibc heap: four paper traders
    reached ~11 GB RSS while tracemalloc saw 0.70 GB live, and `malloc_trim(0)`
    reclaimed 1.1% (the pages were not free, just shot through with survivors).

    The expensive read must therefore happen AT MOST ONCE per event — on the leg
    that completes the partition — not once per leg.
    """
    db = ScalarLedgerFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    _ledger, _scoreboard = _run(db, cfg, ["KXBTC-26JUN0508"])

    n_legs = len(_event_brackets("KXBTC-26JUN0508"))
    assert n_legs > 2, "fixture must be a real multi-leg partition for this to mean anything"

    expensive = _expensive_reads(db)
    assert expensive <= 1, (
        f"{expensive} full ledger reads for a {n_legs}-leg partition — "
        "the per-leg churn is back (pre-fix this equalled the leg count)"
    )
    # ...and the cheap aggregate carried the skips instead.
    assert _prefilter_reads(db) >= n_legs - 1


def test_prefilter_fails_open_so_a_broken_check_never_drops_a_measurement(tmp_path):
    """The pre-filter must never be the reason a score goes unwritten.

    Failing CLOSED here would silently lose measurements — the exact defect class
    this subscriber exists to detect. A pre-filter error costs one redundant read
    (the status quo); a false skip costs a data point forever.
    """
    from sibyl.monitoring.scoreboard import ScoreboardSubscriber

    class Boom:
        def fetch_all_dicts(self, query, params=None):
            raise RuntimeError("pre-filter query exploded")

    sub = ScoreboardSubscriber(db=Boom(), config=ScoreboardConfig(data_root=tmp_path))
    assert sub._partition_incomplete(Boom(), "KXBTC-26JUN0508", "m", 1, "crypto") is False


def test_prefilter_skips_only_when_provably_incomplete(tmp_path):
    """Guard the skip predicate in both directions."""
    from sibyl.monitoring.scoreboard import ScoreboardSubscriber

    class Fake:
        def __init__(self, legs, settled):
            self.row = {"legs": legs, "settled": settled}

        def fetch_all_dicts(self, query, params=None):
            return [self.row]

    sub = ScoreboardSubscriber(db=None, config=ScoreboardConfig(data_root=tmp_path))
    assert sub._partition_incomplete(Fake(5, 3), "e", "m", 1, "crypto") is True
    assert sub._partition_incomplete(Fake(5, 5), "e", "m", 1, "crypto") is False
    # Degenerate answers must fail open, not skip.
    assert sub._partition_incomplete(Fake(0, 0), "e", "m", 1, "crypto") is False


def test_ledger_is_subscribed_before_scoreboard():
    """Lock the ordering invariant the partition pre-filter depends on.

    `_partition_incomplete` COUNTs settled legs to decide whether to skip the
    expensive read. That COUNT must see the settlement that triggered the
    callback. It does only because `SettlementBus.publish` dispatches subscribers
    synchronously in subscription order and the ledger — which commits
    `mark_settled` — is subscribed FIRST.

    Reverse the two `bus.subscribe(...)` calls in cli/factory.py and the last leg
    of every partition would COUNT itself as unsettled, skip, memoise nothing, and
    never be re-triggered by anything: silent permanent starvation of the
    measurement series. An implicit invariant nobody can see is worth a test.
    """
    import re
    from pathlib import Path

    src = Path(__file__).resolve().parents[3] / "src" / "sibyl" / "cli" / "factory.py"
    text = src.read_text()
    ledger_at = text.index("bus.subscribe(alpha_ledger)")
    scoreboard_at = text.index("bus.subscribe(scoreboard)")
    assert ledger_at < scoreboard_at, (
        "AlphaEventLedger must be subscribed BEFORE ScoreboardSubscriber — the "
        "partition pre-filter's COUNT would otherwise miss its own settlement"
    )
    # And the bus must still dispatch in order, synchronously.
    bus = (src.parents[1] / "learning" / "settlement_bus.py").read_text()
    assert re.search(r"for sub in subs:\s*\n\s*try:\s*\n\s*sub\.on_settlement\(event\)", bus), (
        "SettlementBus.publish no longer dispatches synchronously in order — the "
        "pre-filter's visibility assumption needs re-verifying"
    )
