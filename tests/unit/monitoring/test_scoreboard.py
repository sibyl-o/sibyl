"""End-to-end tests for the ADR-021 PR-2 ScoreboardSubscriber (NFL slice).

The real spine, DB-free via an in-memory ``LedgerScoreboardFakeDb`` that models
BOTH ``alpha_event_ledger`` and ``model_performance_series`` plus the
``fetch_all_dicts`` the scoreboard reads with:

    mint provenance → record_prediction (open row) → settlement event →
    ledger.on_settlement back-fills → scoreboard.on_settlement computes a real
    Brier / ECE / rank-IC with a bootstrap CI → writes data/nfl/rolling_ic.jsonl

Assertions cover the panel marching orders: the sidecar shape matches the real
portal parser; signal vs executed are distinct (NOT conflated); a NULL
``cost_cents`` is reported gross-labelled, never zero-costed; and the metric
values are correct on a known fixture.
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
from sibyl.monitoring.scoreboard import (
    _LEDGER_SELECT,
    ScoreboardConfig,
    ScoreboardSubscriber,
    _dedupe_earliest_per_contract,
    compute_scoreboard,
    sidecar_record,
)
from sibyl.monitoring.scoreboard_metrics import brier_score, rank_ic
from sibyl.trading.signal import Signal

# ── In-memory FakeDb modelling BOTH ledger + series + the scoreboard SELECT ──


class LedgerScoreboardFakeDb:
    """Models ``alpha_event_ledger`` (INSERT/UPDATE) + ``model_performance_series``
    (INSERT) + the scoreboard ``fetch_all_dicts`` SELECT, in memory."""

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

    # -- INSERTs (ledger open row + series row) --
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

    # -- UPDATE … RETURNING (mark_settled) --
    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> tuple[Any, ...] | None:
        params = params or ()
        q = query.strip()
        if q.startswith("UPDATE alpha_event_ledger"):
            # Index relative to the settle-field count so a future SET-clause field
            # (e.g. ADR-021 realized_value) shifts the WHERE params automatically.
            _n = len(self._SETTLE_COLS)
            settle = dict(zip(self._SETTLE_COLS, params[:_n], strict=True))
            if "WHERE prediction_id=%s" in q:
                pid = params[_n]
                row = self.ledger.get(pid)
                if row is not None and row.get("settled_at") is None:
                    row.update(settle)
                    return (pid,)
                return None
            if "WHERE model_id=%s" in q:
                model_id, model_version, contract_id, predicted_at = params[_n : _n + 4]
                for row in self.ledger.values():
                    if (
                        row.get("settled_at") is None
                        and row["model_id"] == model_id
                        and row["model_version"] == model_version
                        and row["contract_id"] == contract_id
                        and row["predicted_at"] == predicted_at
                    ):
                        row.update(settle)
                        return (row["prediction_id"],)
                return None
        raise AssertionError(f"unexpected execute_returning: {q}")

    # -- SELECT (scoreboard reads the settled cohort) --
    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        params = params or ()
        assert "FROM alpha_event_ledger" in query
        # 5th param = the series-epoch floor (panel F5). The FakeDb ignores it —
        # the Python epoch backstop is the tested path; SQL applies it in prod.
        model_id, model_version, domain, cutoff, _epoch = params
        out: list[dict[str, Any]] = []
        for row in self.ledger.values():
            if row.get("settled_at") is None:
                continue
            if bool(row.get("is_backtest")):
                continue
            if row["model_id"] != model_id or row["model_version"] != model_version:
                continue
            if row.get("domain") != domain:
                continue
            if row["settled_at"] < cutoff:
                continue
            out.append(dict(row))
        out.sort(key=lambda r: r["settled_at"])
        return out


# ── Helpers ──────────────────────────────────────────────────────────────────


def _signal(
    cid: str,
    prob: float,
    market: int,
    *,
    side: Side = Side.YES,
    model_id: str = "nfl_v3",
    model_version: int = 3,
    domain: str = "nfl",
) -> Signal:
    sig = Signal(
        contract_id=cid,
        side=side,
        quantity=10,
        price_cents=market,
        edge_cents=round(prob * 100) - market,
        model_prob=prob,
        confidence=0.8,
        strategy="directional",
        domain=domain,
        metadata={},
    )
    mint_signal_provenance(sig, model_id=model_id, model_version=model_version, regime_id="1")
    return sig


def _settlement(
    sig: Signal, *, outcome: bool, pnl: int, cost: int | None = None
) -> SettlementEvent:
    m = sig.metadata
    return SettlementEvent(
        contract_id=sig.contract_id,
        predicted_prob=sig.model_prob,
        outcome=outcome,
        realized_pnl_cents=pnl,
        side=sig.side.value,
        domain=sig.domain,
        settled_at=datetime.now(UTC),
        prediction_id=m.get("prediction_id"),
        model_id=m.get("model_id"),
        model_version=m.get("model_version"),
        opened_at=sig.created_at,
        entry_price_cents=sig.price_cents,
        edge_cents=sig.edge_cents,
        regime_id=m.get("regime_id"),
        cost_cents=cost,
    )


# A deterministic 4-prediction fixture with hand-checkable metrics.
#   probs [.7,.6,.4,.3], outcomes [Y,Y,N,N]
#   Brier = (0.09+0.16+0.16+0.09)/4 = 0.125 ; hit-rate = 1.0 ; edge = 0
_FIXTURE = [
    # (contract, prob, market_cents, outcome, gross_pnl_cents)
    ("KXNFLGAME-26-KC", 0.7, 60, True, 400),
    ("KXNFLGAME-26-BUF", 0.6, 55, True, 300),
    ("KXNFLGAME-26-MIA", 0.4, 45, False, 100),
    ("KXNFLGAME-26-NYJ", 0.3, 40, False, 50),
]


def _run_full_flow(
    db: LedgerScoreboardFakeDb, config: ScoreboardConfig, *, cost: int | None = None
):
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=config)
    for cid, prob, market, outcome, pnl in _FIXTURE:
        sig = _signal(cid, prob, market)
        ledger.record_prediction(sig, market_price_cents=market)
        ev = _settlement(sig, outcome=outcome, pnl=pnl, cost=cost)
        # Simulate the bus delivering to subscribers in subscription order:
        # ledger FIRST (back-fills the row), scoreboard SECOND (reads it).
        ledger.on_settlement(ev)
        scoreboard.on_settlement(ev)
    return ledger, scoreboard


# ── Pure compute correctness on the known fixture ───────────────────────────


def test_compute_scoreboard_known_fixture_values():
    rows = [
        {
            "predicted_prob": prob,
            "outcome": outcome,
            "side_known": True,
            # Real ledger rows always carry `side`; the converter fails closed
            # without it. "yes" == these fixtures' prices are canonical P(YES).
            "side": "yes",
            "market_price_cents": market,
            "gross_pnl_cents": pnl,
            "cost_cents": None,
            "realized_pnl_cents": pnl,
        }
        for _cid, prob, market, outcome, pnl in _FIXTURE
    ]
    cfg = ScoreboardConfig(bootstrap_n=200)
    res = compute_scoreboard(rows, model_id="nfl_v3", model_version=3, domain="nfl", config=cfg)

    probs = [r["predicted_prob"] for r in rows]
    outs = [1.0 if r["outcome"] else 0.0 for r in rows]
    assert res.signal.n == 4
    assert res.signal.brier == pytest.approx(0.125)
    assert res.signal.brier == pytest.approx(brier_score(outs, probs))
    assert res.signal.rank_ic == pytest.approx(rank_ic(probs, outs))
    assert res.signal.hit_rate == pytest.approx(1.0)
    assert res.signal.edge_vs_market == pytest.approx(0.0)
    # Brier CI brackets the point estimate.
    assert res.signal.brier_ci_low <= res.signal.brier <= res.signal.brier_ci_high


# ── Panel: signal vs executed are DISTINCT (never conflated) ────────────────


def test_signal_and_executed_are_distinct_blocks():
    rows = [
        {
            "predicted_prob": prob,
            "outcome": outcome,
            "side_known": True,
            # Real ledger rows always carry `side`; the converter fails closed
            # without it. "yes" == these fixtures' prices are canonical P(YES).
            "side": "yes",
            "market_price_cents": market,
            "gross_pnl_cents": pnl,
            "cost_cents": None,
            "realized_pnl_cents": pnl,
        }
        for _cid, prob, market, outcome, pnl in _FIXTURE
    ]
    # Inject one settled-but-UNFILLED name (outcome present, no fill / no P&L).
    # This is the PR-3+ shape (a market-settler back-filling unfilled names); in
    # PR-1's NFL bus flow the cohorts coincide. It proves the partition is real,
    # not cosmetic: signal counts it, executed does not.
    rows.append(
        {
            "predicted_prob": 0.55,
            "outcome": True,
            "side_known": True,
            "market_price_cents": 50,
            "gross_pnl_cents": None,  # never filled → no realized P&L
            "cost_cents": None,
            "realized_pnl_cents": None,
        }
    )
    cfg = ScoreboardConfig(bootstrap_n=100)
    res = compute_scoreboard(rows, model_id="nfl_v3", model_version=3, domain="nfl", config=cfg)

    # Distinct cohort SIZES.
    assert res.signal.n == 5  # all settled predictions (model quality)
    assert res.executed.n == 4  # filled subset only (execution quality)
    assert res.health["signal_executed_coincide"] is False
    # Distinct QUANTITIES: signal carries probabilistic skill; executed carries
    # realized economics. Neither block borrows the other's number.
    assert res.signal.brier is not None
    assert res.executed.realized_return_gross is not None
    assert res.executed.brier is None  # executed block is NOT a probabilistic score
    assert res.signal.realized_return_gross is None  # signal block is NOT a P&L score


# ── Panel: NULL cost is gross-labelled, NEVER zero-costed ────────────────────


def test_null_cost_is_gross_not_zero_costed():
    rows = [
        {
            "predicted_prob": prob,
            "outcome": outcome,
            "side_known": True,
            # Real ledger rows always carry `side`; the converter fails closed
            # without it. "yes" == these fixtures' prices are canonical P(YES).
            "side": "yes",
            "market_price_cents": market,
            "gross_pnl_cents": pnl,
            "cost_cents": None,  # un-costed (the live NFL state — publish carries NULL)
            "realized_pnl_cents": pnl,
        }
        for _cid, prob, market, outcome, pnl in _FIXTURE
    ]
    cfg = ScoreboardConfig(bootstrap_n=50)
    res = compute_scoreboard(rows, model_id="nfl_v3", model_version=3, domain="nfl", config=cfg)
    assert res.executed.realized_return_net is None  # NOT 0 — no costed rows
    assert res.executed.n_costed == 0
    assert res.executed.realized_return_gross is not None  # gross IS reported
    assert res.health["realized_return_is_gross"] is True


def test_known_cost_nets_only_over_costed_rows():
    # 2 costed rows, 2 un-costed. Net must average ONLY the costed two; the
    # un-costed rows are NOT folded in at cost=0.
    rows = [
        {
            "predicted_prob": 0.7,
            "outcome": True,
            "side_known": True,
            "market_price_cents": 100,
            "gross_pnl_cents": 400,
            "cost_cents": 40,
            "realized_pnl_cents": 360,
        },
        {
            "predicted_prob": 0.6,
            "outcome": True,
            "side_known": True,
            "market_price_cents": 100,
            "gross_pnl_cents": 200,
            "cost_cents": 20,
            "realized_pnl_cents": 180,
        },
        {
            "predicted_prob": 0.4,
            "outcome": False,
            "side_known": True,
            "market_price_cents": 100,
            "gross_pnl_cents": 100,
            "cost_cents": None,
            "realized_pnl_cents": 100,
        },
        {
            "predicted_prob": 0.3,
            "outcome": False,
            "side_known": True,
            "market_price_cents": 100,
            "gross_pnl_cents": 50,
            "cost_cents": None,
            "realized_pnl_cents": 50,
        },
    ]
    cfg = ScoreboardConfig(bootstrap_n=50)
    res = compute_scoreboard(rows, model_id="nfl_v3", model_version=3, domain="nfl", config=cfg)
    assert res.executed.n_costed == 2
    # net = mean((400-40)/100, (200-20)/100) = mean(3.6, 1.8) = 2.7
    assert res.executed.realized_return_net == pytest.approx(2.7)
    # gross = mean over all 4 filled rows with an entry basis.
    assert res.executed.realized_return_gross == pytest.approx((4.0 + 2.0 + 1.0 + 0.5) / 4)
    assert res.health["realized_return_is_gross"] is False


# ── Panel: directional skill excludes side_known=False ──────────────────────


def test_side_unknown_excluded_from_directional_but_counts_for_brier():
    rows = [
        {
            "predicted_prob": 0.7,
            "outcome": True,
            "side_known": True,
            "market_price_cents": 60,
            "gross_pnl_cents": 1,
            "cost_cents": None,
            "realized_pnl_cents": 1,
        },
        {
            "predicted_prob": 0.6,
            "outcome": True,
            "side_known": True,
            "market_price_cents": 55,
            "gross_pnl_cents": 1,
            "cost_cents": None,
            "realized_pnl_cents": 1,
        },
        {
            "predicted_prob": 0.2,
            "outcome": False,
            "side_known": False,  # side-less
            "market_price_cents": 30,
            "gross_pnl_cents": -1,
            "cost_cents": None,
            "realized_pnl_cents": -1,
        },
    ]
    cfg = ScoreboardConfig(bootstrap_n=50)
    res = compute_scoreboard(rows, model_id="nfl_v3", model_version=3, domain="nfl", config=cfg)
    assert res.signal.n == 3  # Brier/ECE over ALL three (incl. side-less)
    assert res.signal.n_directional == 2  # rank-IC/hit-rate over side_known only


# ── End-to-end through the ledger + bus + sidecar ───────────────────────────


def test_end_to_end_nfl_flow_writes_portal_sidecar(tmp_path):
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=200, data_root=tmp_path)
    _ledger, scoreboard = _run_full_flow(db, cfg)

    # A real series point was computed + persisted.
    assert scoreboard.computed >= 1
    assert scoreboard.last_result is not None
    assert len(db.series) >= 1

    # The JSONL sidecar exists at the portal-globbed path.
    sidecar = tmp_path / "nfl" / "rolling_ic.jsonl"
    assert sidecar.is_file()
    lines = [json.loads(line) for line in sidecar.read_text().splitlines() if line.strip()]
    last = lines[-1]

    # Headline reflects all 4 settled predictions, with the hand-checked values.
    assert last["n_observations"] == 4
    assert last["brier"] == pytest.approx(0.125)
    probs = [p for _c, p, _m, _o, _pl in _FIXTURE]
    outs = [1.0 if o else 0.0 for _c, _p, _m, o, _pl in _FIXTURE]
    assert last["rank_ic"] == pytest.approx(rank_ic(probs, outs))
    assert last["ci_low"] is not None and last["ci_high"] is not None


def test_sidecar_shape_matches_real_portal_parser(tmp_path):
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=100, data_root=tmp_path)
    _ledger, scoreboard = _run_full_flow(db, cfg)
    rec = sidecar_record(scoreboard.last_result)

    # Exact keys the spec mandates are all present.
    for key in ("computed_at", "rank_ic", "n_observations", "brier", "ece", "ci_low", "ci_high"):
        assert key in rec

    # Faithful mirror of the portal's per-line parse loop
    # (monitoring/portal_routes.py api_portal_rolling_ic, ~lines 6572-6596):
    # it consumes ONLY computed_at(or ts) + rank_ic, requires both non-None, the
    # timestamp ISO-parseable and rank_ic float-able, and filters by window.
    def portal_renders(row: dict[str, Any], window_days: int = 365) -> float | None:
        ts_iso = row.get("computed_at") or row.get("ts")
        rank_ic_raw = row.get("rank_ic")
        if ts_iso is None or rank_ic_raw is None:
            return None
        ts_dt = datetime.fromisoformat(str(ts_iso).replace("Z", "+00:00"))
        if ts_dt.tzinfo is None:
            ts_dt = ts_dt.replace(tzinfo=UTC)
        if ts_dt < datetime.now(UTC) - timedelta(days=window_days):
            return None
        return float(rank_ic_raw)

    rendered = portal_renders(rec)
    assert rendered is not None
    assert rendered == pytest.approx(rec["rank_ic"])
    # The domain is one the portal's sidecar loop reads (flips not_tracked→live).
    assert "nfl" in ("crypto", "nfl", "mlb", "nhl", "weather", "economics", "futures")


# ── Replay dedup + gates ────────────────────────────────────────────────────


def test_scoreboard_dedups_replayed_settlement(tmp_path):
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    sig = _signal("KXNFLGAME-26-KC", 0.7, 60)
    ledger.record_prediction(sig, market_price_cents=60)
    ev = _settlement(sig, outcome=True, pnl=400)
    ledger.on_settlement(ev)
    scoreboard.on_settlement(ev)
    n_after_first = scoreboard.computed
    # PgEventBus 24h replay / NOTIFY fan-out delivers the identical event again.
    scoreboard.on_settlement(ev)
    assert scoreboard.computed == n_after_first  # deduped, no second series point


def test_scoreboard_skips_backtest(tmp_path):
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    sig = _signal("KXNFLGAME-26-KC", 0.7, 60)
    ev = _settlement(sig, outcome=True, pnl=400)
    object.__setattr__(ev, "is_backtest", True)  # frozen dataclass — force the marker
    scoreboard.on_settlement(ev)
    assert scoreboard.skipped_backtest == 1
    assert scoreboard.computed == 0


def test_scoreboard_skips_unattributable_settlement(tmp_path):
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    ev = SettlementEvent(
        contract_id="KXNFLGAME-26-KC",
        predicted_prob=0.7,
        outcome=True,
        realized_pnl_cents=400,
        side="yes",
        domain="nfl",
        settled_at=datetime.now(UTC),
        # no model_id / model_version
    )
    scoreboard.on_settlement(ev)
    assert scoreboard.skipped_no_identity == 1
    assert scoreboard.computed == 0


def test_scoreboard_ignores_unconfigured_domain(tmp_path):
    # nhl is in neither domains nor scalar_bracket_domains (offseason, deferred) →
    # the subscriber must ignore its settlements (no row, no double-write).
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)  # domains=("nfl","mlb")
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    ev = SettlementEvent(
        contract_id="KXNHLGAME-26-NYR",
        predicted_prob=0.7,
        outcome=True,
        realized_pnl_cents=400,
        side="yes",
        domain="nhl",
        settled_at=datetime.now(UTC),
        model_id="nhl_v1",
        model_version=1,
    )
    scoreboard.on_settlement(ev)
    assert scoreboard.computed == 0
    # No equities double-write either: nothing is written for non-configured domains.
    assert db.series == []


def test_end_to_end_mlb_binary_flow_writes_brier_sidecar(tmp_path):
    """ADR-021 PR-3b: an mlb (binary) settlement routes through the binary
    compute_scoreboard (Brier / rank-IC), NOT the scalar RPS path, and writes the
    ``data/mlb/rolling_ic.jsonl`` sidecar — same hand-checked fixture as NFL."""
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=200, data_root=tmp_path)  # domains=("nfl","mlb")
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    # probs [.7,.6,.4,.3], outcomes [Y,Y,N,N] → Brier 0.125, hit-rate 1.0 (as NFL).
    fixture = [
        ("KXMLBGAME-26JUN302140LAASEA-LAA", 0.7, 60, True, 400),
        ("KXMLBGAME-26JUN302040MIACOL-COL", 0.6, 55, True, 300),
        ("KXMLBGAME-26JUL011940TBKC-KC", 0.4, 45, False, 100),
        ("KXMLBGAME-26JUL011235CWSBAL-BAL", 0.3, 40, False, 50),
    ]
    for cid, prob, market, outcome, pnl in fixture:
        sig = _signal(cid, prob, market, domain="mlb", model_id="mlb_v1", model_version=1)
        ledger.record_prediction(sig, market_price_cents=market)
        ev = _settlement(sig, outcome=outcome, pnl=pnl)
        ledger.on_settlement(ev)
        scoreboard.on_settlement(ev)

    assert scoreboard.computed >= 1
    assert len(db.series) >= 1
    # Binary route: the persisted series row is Brier-scored, never rps.
    assert db.series[-1].get("metric_kind") in (None, "brier")
    assert db.series[-1].get("rps") in (None, "")
    # Sidecar at the mlb path the portal globs, with the hand-checked Brier.
    sidecar = tmp_path / "mlb" / "rolling_ic.jsonl"
    assert sidecar.is_file()
    last = json.loads(sidecar.read_text().splitlines()[-1])
    assert last["n_observations"] == 4
    assert last["brier"] == pytest.approx(0.125)
    assert last["rank_ic"] is not None


def test_end_to_end_economics_binary_strikes_flow(tmp_path):
    """WS-3 interim economics series: threshold strikes (KXGDP/KXCPI/…) route
    through the binary Brier path, while (a) the Fed PARTITION (KXFEDDECISION,
    exactly-one-of) is prefix-EXCLUDED — binary-scoring a partition's legs is the
    shape error the RECORD_ONLY deferral existed to prevent — and (b) rows
    recorded before the 2026-07-01 series epoch (pre-#1161 flipped
    bet-confidence) are epoch-EXCLUDED. Both exclusions are counted into health.

    The hand-checked Brier is over ONLY the three clean strikes:
      probs [.7,.3,.6], outcomes [Y,N,Y] → ((.3)²+(.3)²+(.4)²)/3 = 0.11333.
    The excluded rows carry deliberately terrible probs (0.9 vs opposite
    outcomes) so a dropped guard shifts the Brier far outside the approx
    tolerance — the assertion fails the way the guard would fail.
    """
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=200, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)

    def _econ_signal(cid: str, prob: float, market: int) -> Signal:
        return _signal(
            cid, prob, market, domain="economics", model_id="economics_bayesian_v3", model_version=3
        )

    clean = [
        ("KXGDP-26JUL-T2.5", 0.7, 60, True),
        ("KXGDP-26JUL-T3.5", 0.3, 40, False),
        ("KXCPI-26JUL-T0.3", 0.6, 55, True),
    ]
    for cid, prob, market, outcome in clean:
        sig = _econ_signal(cid, prob, market)
        ledger.record_prediction(sig, market_price_cents=market)
        ev = _settlement(sig, outcome=outcome, pnl=0)
        ledger.on_settlement(ev)
        scoreboard.on_settlement(ev)

    # (a) A Fed-partition leg: settled, identity-complete — excluded by prefix only.
    # Its settlement must not even trigger a recompute (panel F3: the cohort is
    # unchanged, so recomputing would only append a redundant sidecar point).
    fed = _econ_signal("KXFEDDECISION-26JUL-C25", 0.9, 85)
    ledger.record_prediction(fed, market_price_cents=85)
    fed_ev = _settlement(fed, outcome=False, pnl=0)
    ledger.on_settlement(fed_ev)
    computed_before_fed = scoreboard.computed
    scoreboard.on_settlement(fed_ev)
    assert scoreboard.computed == computed_before_fed  # F3: no recompute triggered

    # (b) A pre-epoch threshold row: recorded before the #1161 fix deployed, so its
    # predicted_prob is the flipped bet-confidence. Backdate the ledger row.
    old = _econ_signal("KXGDP-26JUN-T1.5", 0.9, 85)
    old_pid = ledger.record_prediction(old, market_price_cents=85)
    db.ledger[old_pid]["predicted_at"] = datetime(2026, 6, 30, 12, 0, tzinfo=UTC)
    old_ev = _settlement(old, outcome=False, pnl=0)
    ledger.on_settlement(old_ev)
    scoreboard.on_settlement(old_ev)

    assert scoreboard.computed >= 1
    sidecar = tmp_path / "economics" / "rolling_ic.jsonl"
    assert sidecar.is_file()
    last = json.loads(sidecar.read_text().splitlines()[-1])
    assert last["n_observations"] == 3  # partition + pre-epoch rows excluded
    assert last["brier"] == pytest.approx(0.34 / 3)
    # Both exclusions are visible in health, never silent.
    health = scoreboard.last_result.health
    assert health["non_game_rows_excluded"] == 1
    assert health["pre_epoch_rows_excluded"] == 1
    assert health["series_epoch"] == "2026-07-01T00:00:00+00:00"
    # Panel F4: 3 strikes across 2 releases (KXGDP-26JUL ×2, KXCPI-26JUL ×1) —
    # the dependence between same-release legs is visible, not laundered into n.
    assert health["n_event_groups"] == 2


def test_straddling_contract_keeps_its_post_epoch_row(tmp_path):
    """Panel F5: a contract with rows on BOTH sides of the series epoch (8 live
    economics contracts) must keep its earliest POST-epoch row — epoch filtering
    runs BEFORE the per-contract dedup, in Python here and inside the SQL
    subquery in prod (asserted by the _LEDGER_SELECT invariant test). The
    pre-fix ordering surfaced the corrupt earliest row and then dropped the
    contract whole."""
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=100, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)

    # Pre-epoch row: recorded 2026-06-30 (flipped-prob era), settled directly.
    old = _signal(
        "KXGDP-26JUL-T2.0",
        0.9,
        85,
        domain="economics",
        model_id="economics_bayesian_v3",
        model_version=3,
    )
    old_pid = ledger.record_prediction(old, market_price_cents=85)
    db.ledger[old_pid]["predicted_at"] = datetime(2026, 6, 30, 12, 0, tzinfo=UTC)
    db.ledger[old_pid]["settled_at"] = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)
    db.ledger[old_pid]["outcome"] = False

    # Post-epoch row for the SAME contract (restart re-mint), settled via event.
    new = _signal(
        "KXGDP-26JUL-T2.0",
        0.7,
        60,
        domain="economics",
        model_id="economics_bayesian_v3",
        model_version=3,
    )
    ledger.record_prediction(new, market_price_cents=60)
    ev = _settlement(new, outcome=True, pnl=0)
    ledger.on_settlement(ev)
    scoreboard.on_settlement(ev)

    assert scoreboard.last_result is not None
    # The contract survives with its clean post-epoch row (n=1), the corrupt
    # pre-epoch row is excluded — not the whole contract.
    assert scoreboard.last_result.signal.n == 1
    assert scoreboard.last_result.health["pre_epoch_rows_excluded"] == 1
    sidecar = tmp_path / "economics" / "rolling_ic.jsonl"
    last = json.loads(sidecar.read_text().splitlines()[-1])
    assert last["n_observations"] == 1
    assert last["brier"] == pytest.approx(0.09)  # (0.7-1)² — the clean row only


def test_scoreboard_surfaces_ledger_health_counters(tmp_path):
    # Panel order: the ledger-health counters (a biased denominator) must be
    # visible in the scoreboard output.
    db = LedgerScoreboardFakeDb()
    ledger = AlphaEventLedger(db=db)
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg, ledger=ledger)
    # A prediction with no model identity bumps the ledger's skipped counter.
    bad = Signal(
        contract_id="KXNFLGAME-26-XX",
        side=Side.YES,
        quantity=1,
        price_cents=50,
        edge_cents=0,
        model_prob=0.5,
        confidence=0.5,
        strategy="directional",
        domain="nfl",
        metadata={},
    )
    ledger.record_prediction(bad)  # no model_id → skipped_missing_identity += 1
    assert ledger.skipped_missing_identity == 1

    for cid, prob, market, outcome, pnl in _FIXTURE:
        sig = _signal(cid, prob, market)
        ledger.record_prediction(sig, market_price_cents=market)
        ev = _settlement(sig, outcome=outcome, pnl=pnl)
        ledger.on_settlement(ev)
        scoreboard.on_settlement(ev)

    assert scoreboard.last_result is not None
    health = scoreboard.last_result.health
    assert health["ledger_skipped_missing_identity"] == 1
    assert health["ledger_unmatched_settlements"] == 0
    assert "scoreboard_skipped_no_identity" in health


def test_scoreboard_write_failure_is_fail_soft(tmp_path):
    # A DB that raises on the series INSERT must NOT propagate into the settle path.
    class _BoomDb(LedgerScoreboardFakeDb):
        def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
            if query.lstrip().startswith("INSERT INTO model_performance_series"):
                raise RuntimeError("db down")
            super().execute(query, params)

    db = _BoomDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    # Should not raise.
    _ledger, scoreboard = _run_full_flow(db, cfg)
    # The failure was swallowed; no series point recorded as "computed".
    assert scoreboard.last_result is None or scoreboard.computed == 0


@pytest.mark.parametrize("outage", ["unavailable", "write_failed"])
def test_failed_scoring_can_be_replayed_after_database_recovery(tmp_path, monkeypatch, outage):
    class RecoveringDb(LedgerScoreboardFakeDb):
        fail = False

        def execute(self, query, params=None):
            if self.fail and query.lstrip().startswith("INSERT INTO model_performance_series"):
                raise RuntimeError("temporary database outage")
            return super().execute(query, params)

    db = RecoveringDb()
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(
        db=db, config=ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    )
    sig = _signal("KXNFLGAME-26-KC", 0.7, 60)
    ledger.record_prediction(sig)
    event = _settlement(sig, outcome=True, pnl=400)
    ledger.mark_settled(event)
    if outage == "unavailable":
        import sibyl.db

        def unavailable():
            raise RuntimeError("temporary database outage")

        monkeypatch.setattr(sibyl.db, "get_db", unavailable)
        scoreboard._db_explicit = None
    else:
        db.fail = True
    scoreboard.on_settlement(event)
    assert db.series == []

    scoreboard._db_explicit = db
    db.fail = False
    scoreboard.on_settlement(event)
    assert scoreboard.computed == 1
    assert len(db.series) == 1
    scoreboard.on_settlement(event)
    assert len(db.series) == 1


# ── Task #54: paper-daemon re-emission dedup (measurement-correctness) ───────


def test_dedupe_earliest_per_contract_keeps_one_row_per_contract():
    # Three re-emissions of contract A (drifting prob) + one of B. Dedup must keep
    # ONE row per contract — the EARLIEST predicted_at (decision-time forecast).
    t0 = datetime(2026, 6, 1, tzinfo=UTC)
    rows = [
        {"contract_id": "A", "predicted_at": t0 + timedelta(hours=2), "predicted_prob": 0.5},
        {"contract_id": "A", "predicted_at": t0, "predicted_prob": 0.8},  # earliest
        {"contract_id": "A", "predicted_at": t0 + timedelta(hours=1), "predicted_prob": 0.3},
        {"contract_id": "B", "predicted_at": t0 + timedelta(hours=5), "predicted_prob": 0.4},
    ]
    out = _dedupe_earliest_per_contract(rows)
    by_cid = {r["contract_id"]: r for r in out}
    assert len(out) == 2  # one per distinct contract, NOT four rows
    assert by_cid["A"]["predicted_at"] == t0  # earliest predicted_at wins
    assert by_cid["A"]["predicted_prob"] == 0.8  # the decision-time prob, not a re-score
    assert by_cid["B"]["predicted_prob"] == 0.4


def test_dedupe_passthrough_rows_without_contract_id():
    # A row with no contract_id (defensive) passes through unchanged; two same-cid
    # rows with a None predicted_at collapse to ONE (incumbent kept on a None tie).
    rows = [
        {"predicted_at": None, "predicted_prob": 0.5},  # no contract_id
        {"predicted_at": None, "predicted_prob": 0.6},  # no contract_id
        {"contract_id": "A", "predicted_at": None, "predicted_prob": 0.7},
        {"contract_id": "A", "predicted_at": None, "predicted_prob": 0.9},
    ]
    out = _dedupe_earliest_per_contract(rows)
    assert len(out) == 3  # 2 contract-less passthrough + 1 collapsed "A"
    assert sum(1 for r in out if r.get("contract_id") == "A") == 1


def test_reemission_counts_one_observation_per_contract_and_scores_earliest(tmp_path):
    """Task #54: a held bet re-emitted every scan cycle mints a FRESH ledger row
    each time (new prediction_id + new predicted_at; the natural key includes
    predicted_at so it never collides). The scoreboard must count ONE observation
    per contract — the earliest (decision-time) prediction — not one per re-emitted
    settled row, or n inflates, the CI is falsely tight, and the metric freezes."""
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=100, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    base = datetime.now(UTC) - timedelta(days=2)

    # Contract A: three re-emissions with a DRIFTING prob; earliest (t0) is 0.8.
    cid_a = "KXNFLGAME-26-KC"
    for k, prob in enumerate((0.8, 0.5, 0.2)):
        sig = _signal(cid_a, prob, 60)
        sig.created_at = base + timedelta(minutes=k)  # predicted_at; t0 is earliest
        ledger.record_prediction(sig, market_price_cents=60)
        ev = _settlement(sig, outcome=True, pnl=400)
        ledger.on_settlement(ev)  # back-fills THIS re-emission's open row
        scoreboard.on_settlement(ev)

    # Contract B: a single, distinct prediction (gives the cohort outcome variance).
    sig_b = _signal("KXNFLGAME-26-BUF", 0.3, 40)
    sig_b.created_at = base + timedelta(minutes=10)
    ledger.record_prediction(sig_b, market_price_cents=40)
    ev_b = _settlement(sig_b, outcome=False, pnl=50)
    ledger.on_settlement(ev_b)
    scoreboard.on_settlement(ev_b)

    # FOUR settled ledger rows (3 re-emissions of A + 1 B) but only 2 distinct
    # contracts — the exact gmk shape (many rows, few contracts).
    settled = [r for r in db.ledger.values() if r.get("settled_at") is not None]
    assert len(settled) == 4

    res = scoreboard.last_result
    assert res is not None
    # ONE observation per contract — NOT one per re-emitted row.
    assert res.signal.n == 2
    # The EARLIEST prediction is scored: A@0.8 (outcome 1), B@0.3 (outcome 0).
    #   Brier = ((1-0.8)^2 + (0-0.3)^2)/2 = (0.04 + 0.09)/2 = 0.065.
    #   (Had it scored the LATEST A=0.2, Brier would be (0.64+0.09)/2 = 0.365.)
    assert res.signal.brier == pytest.approx(0.065)
    # rank_ic is now COMPUTABLE (two distinct obs with outcome variance) — the
    # frozen-metric / NULL-IC symptom of counting one prediction many times is gone.
    assert res.signal.rank_ic is not None


# ── Task #55: re-emission dedup pushed DOWN to SQL (perf follow-up to #1133) ──


def test_ledger_select_pushes_dedup_down_to_sql():
    """The binary read pre-dedups in Postgres via ``DISTINCT ON (contract_id)`` keeping
    the EARLIEST predicted_at, so a held bet's many re-emissions never all stream into
    the process. Invariants the prod query must keep (the FakeDbs don't execute SQL):

    * ``DISTINCT ON (contract_id)`` + ``ORDER BY contract_id, predicted_at ASC`` inner,
      ``ORDER BY settled_at ASC`` outer (earliest-per-contract, chronological result).
    * The exact column list is unchanged (same projection ``compute_scoreboard`` reads).
    * ``FROM alpha_event_ledger`` is still present so the substring-matching FakeDbs match.
    * Exactly five ``%s`` placeholders → the (model_id, model_version, domain,
      cutoff, epoch_floor) param order, with the epoch inside the subquery.
    """
    assert "DISTINCT ON (contract_id)" in _LEDGER_SELECT
    assert "ORDER BY contract_id, predicted_at ASC" in _LEDGER_SELECT
    assert _LEDGER_SELECT.rstrip().endswith("ORDER BY settled_at ASC")
    assert "FROM alpha_event_ledger" in _LEDGER_SELECT  # FakeDb substring match
    # Same projection, verbatim in BOTH the outer and inner SELECT (the inner reuses
    # the identical column ordering after ``DISTINCT ON (contract_id)``).
    # `side` is projected because `market_price_cents` holds the TRADED-SIDE
    # price: a NO row stores 100 - bid, so every probability reader has to
    # complement it (see `canonical_market_p_yes_cents`). Without this column the
    # conversion is a silent no-op and NO rows stay inverted.
    cols = (
        "predicted_prob, outcome, side_known, side, market_price_cents, edge_cents, "
        "gross_pnl_cents, cost_cents, realized_pnl_cents, contract_id, predicted_at, "
        "settled_at, horizon_bucket"
    )
    assert _LEDGER_SELECT.count(cols) == 2  # outer + inner projection, both verbatim
    # 5-param order (model_id, model_version, domain, cutoff, epoch_floor). The
    # epoch predicate must sit INSIDE the subquery, BEFORE the DISTINCT ON picks
    # each contract's earliest row (panel F5: a straddling contract must keep its
    # earliest POST-epoch row, not surface the corrupt pre-epoch one and vanish).
    assert _LEDGER_SELECT.count("%s") == 5
    inner = _LEDGER_SELECT.split(") d ")[0]
    # NULL-tolerant (panel backfill): NULL predicted_at must pass SQL for every
    # domain — the Python backstop is the single NULL authority (counted).
    assert "AND (predicted_at IS NULL OR predicted_at >= %s)" in inner


def test_reemission_result_unchanged_with_sql_pushdown(tmp_path):
    """The SQL pushdown must NOT change the scored result vs the Python-only path.

    The in-memory FakeDb returns EVERY settled row (it substring-matches the query,
    never executes the DISTINCT ON), so the Python ``_dedupe_earliest_per_contract``
    backstop still collapses re-emissions — proving the two paths agree: one
    observation per contract, the earliest prediction scored. Identical to the
    pre-#55 fixture (n=2, Brier=0.065), demonstrating the change is behavior-neutral.
    """
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=100, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    base = datetime.now(UTC) - timedelta(days=2)

    cid_a = "KXNFLGAME-26-KC"
    for k, prob in enumerate((0.8, 0.5, 0.2)):
        sig = _signal(cid_a, prob, 60)
        sig.created_at = base + timedelta(minutes=k)
        ledger.record_prediction(sig, market_price_cents=60)
        ev = _settlement(sig, outcome=True, pnl=400)
        ledger.on_settlement(ev)
        scoreboard.on_settlement(ev)

    sig_b = _signal("KXNFLGAME-26-BUF", 0.3, 40)
    sig_b.created_at = base + timedelta(minutes=10)
    ledger.record_prediction(sig_b, market_price_cents=40)
    ev_b = _settlement(sig_b, outcome=False, pnl=50)
    ledger.on_settlement(ev_b)
    scoreboard.on_settlement(ev_b)

    # FakeDb still surfaces all 4 settled rows (no SQL executed) → Python dedup runs.
    settled = [r for r in db.ledger.values() if r.get("settled_at") is not None]
    assert len(settled) == 4
    res = scoreboard.last_result
    assert res is not None
    assert res.signal.n == 2  # one obs per contract, unchanged
    assert res.signal.brier == pytest.approx(0.065)  # earliest scored, unchanged
    assert res.signal.rank_ic is not None


# ── Backfill: rescore frozen pre-#1133 binary series (mlb cardinality heal) ───


class _RescoreFakeDb(LedgerScoreboardFakeDb):
    """Adds the distinct-binary-keys SELECT (1-param) the rescore driver issues."""

    def fetch_all_dicts(self, query, params=None):
        if query.strip().startswith("SELECT DISTINCT model_id, model_version, domain"):
            (domains,) = params or (None,)
            seen: set = set()
            out: list = []
            for row in self.ledger.values():
                if row.get("settled_at") is None or bool(row.get("is_backtest")):
                    continue
                if row.get("domain") not in domains:
                    continue
                k = (row["model_id"], row["model_version"], row["domain"])
                if k in seen:
                    continue
                seen.add(k)
                out.append(
                    {
                        "model_id": row["model_id"],
                        "model_version": row["model_version"],
                        "domain": row["domain"],
                    }
                )
            return out
        return super().fetch_all_dicts(query, params)


def _reemitted_settled_rows(db, *, cid, model_id, model_version, domain, n):
    """n re-emitted SETTLED rows for ONE contract: same contract_id, distinct
    prediction_id/predicted_at (the paper-daemon re-emission shape)."""
    from datetime import UTC, datetime, timedelta

    settled_at = datetime(2026, 6, 28, 23, 0, tzinfo=UTC)
    for i in range(n):
        db.ledger[f"{cid}-p{i}"] = {
            "prediction_id": f"{cid}-p{i}",
            "model_id": model_id,
            "model_version": model_version,
            "domain": domain,
            "contract_id": cid,
            "predicted_prob": 0.7,
            "outcome": True,
            "side_known": True,
            "market_price_cents": 60,
            "edge_cents": 10,
            "gross_pnl_cents": 400,
            "cost_cents": 0,
            "realized_pnl_cents": 400,
            "predicted_at": settled_at - timedelta(minutes=n - i),  # distinct, ascending
            "settled_at": settled_at,
            "horizon_bucket": "1-4h",
            "is_backtest": False,
        }


def test_rescore_binary_series_heals_reemission_inflated_point(tmp_path):
    # The bug: one mlb contract re-emitted 12×, scored to n=12 BEFORE the #1133 dedup,
    # then frozen (no new settlement re-triggers the now-deduping compute). The
    # backfill re-scores from the deduped ledger → n=1 (matches distinct_contracts).
    db = _RescoreFakeDb()
    _reemitted_settled_rows(
        db, cid="KXMLBGAME-26JUN28-LAA", model_id="mlb_v1", model_version=1, domain="mlb", n=12
    )
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    sub = ScoreboardSubscriber(db=db, config=cfg)

    result = sub.rescore_binary_series()

    assert result == {"keys": 1, "rescored": 1}
    assert db.series, "a series point was upserted"
    assert db.series[-1]["n_observations"] == 1  # deduped — NOT the 12 re-emissions


def test_rescore_binary_series_empty_db_is_noop(tmp_path):
    db = _RescoreFakeDb()
    sub = ScoreboardSubscriber(db=db, config=ScoreboardConfig(data_root=tmp_path))
    assert sub.rescore_binary_series() == {"keys": 0, "rescored": 0}
    assert db.series == []


def test_rescore_binary_series_skips_scalar_and_crps_domains(tmp_path):
    # The binary backfill must NOT touch crypto (scalar) / weather (crps) keys — those
    # are scored by their own compute and self-heal on their own settlements.
    db = _RescoreFakeDb()
    _reemitted_settled_rows(
        db, cid="KXMLBGAME-26JUN28-LAA", model_id="mlb_v1", model_version=1, domain="mlb", n=3
    )
    _reemitted_settled_rows(
        db,
        cid="KXBTC-26JUN2901-B1600",
        model_id="crypto_v16b",
        model_version=0,
        domain="crypto",
        n=3,
    )
    sub = ScoreboardSubscriber(db=db, config=ScoreboardConfig(bootstrap_n=50, data_root=tmp_path))

    result = sub.rescore_binary_series()  # cfg.domains = ("nfl", "mlb") only

    assert result["keys"] == 1  # only the mlb (binary) key, crypto excluded


def test_binary_series_excludes_non_game_tickers(tmp_path):
    """Game-ticker guard (2026-07-12): the off-season NFL sweep recorded
    season-futures predictions (legacy KXNFL-{YY}-WIN-{TEAM}) under the GAME
    model — when those settle they must not blend into the game Brier/IC
    series. Excluded rows are counted into health, never silently dropped."""
    db = LedgerScoreboardFakeDb()
    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)

    game = _signal("KXNFLGAME-26SEP08KCBAL-KC", 0.7, 60)
    futures = _signal("KXNFL-26-WIN-KC", 0.9, 30)
    ledger.record_prediction(game, market_price_cents=60)
    ledger.record_prediction(futures, market_price_cents=30)

    ev_f = _settlement(futures, outcome=True, pnl=700)
    ledger.on_settlement(ev_f)
    scoreboard.on_settlement(ev_f)
    # Futures-only cohort → zero game rows → no series point at all.
    assert scoreboard.computed == 0

    ev_g = _settlement(game, outcome=True, pnl=400)
    ledger.on_settlement(ev_g)
    scoreboard.on_settlement(ev_g)
    res = scoreboard.last_result
    assert res is not None
    assert res.signal.n == 1  # only the game contract scored
    assert res.health["non_game_rows_excluded"] == 1
    # The sample must ride with the count for prefix-only domains (nfl has no
    # series epoch) — regression pin: the WS-3 epoch-guard insertion briefly
    # moved this line under the epoch branch, which would have silently dropped
    # the diagnostic for every sports domain.
    assert res.health["non_game_excluded_sample"] == ["KXNFL-26-WIN-KC"]
