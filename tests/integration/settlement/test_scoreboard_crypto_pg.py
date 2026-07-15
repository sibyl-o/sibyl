"""Real-PG end-to-end for the ADR-021 PR-3a scalar-bracket (crypto) RPS scoreboard.

The full spine against devdb: record the full bracket ladder of two crypto events
(3 ordered brackets each) into ``alpha_event_ledger`` with the partition geometry,
settle every bracket (exactly one YES per event), drive the ScoreboardSubscriber
crypto branch, and assert a real ``model_performance_series`` row with
``metric_kind='rps'``, ``n_events=2``, a non-null ``rps`` in [0, 1], plus the
portal ``data/crypto/rolling_ic.jsonl`` sidecar carrying ``metric_kind='rps'`` +
``rps`` + ``rank_ic=None``.

Skips if devdb is unavailable or the migration is not at 040 (the ``rps`` column).
Run: ``uv run pytest tests/integration/settlement/test_scoreboard_crypto_pg.py -m integration -o "addopts=" -q``
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger, mint_signal_provenance
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.monitoring.scoreboard import ScoreboardConfig, ScoreboardSubscriber
from sibyl.trading.signal import Signal

pytestmark = [pytest.mark.integration, pytest.mark.db]

_MODEL_ID = "crypto_p3a_integ_scoreboard"
_VERSION = 1
_EVENTS = ["KXBTC-26JUN0508", "KXBTC-26JUN0512"]
# 3 ordered brackets: less[,100] / between[100,110] / greater[110,]. probs
# [.2,.5,.3], realized = between → per-event RPS = 0.065, mean over 2 events = 0.065.
_BRACKETS = [
    ("B100", 0.2, "less", None, 100.0, False),
    ("B110", 0.5, "between", 100.0, 110.0, True),
    ("T110", 0.3, "greater", 110.0, None, False),
]


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"sibyl.db import failed: {e}")
    try:
        instance = SibylDatabase.from_env()
        instance.fetch_one("SELECT 1")
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"devdb unavailable: {e}")
    if instance.fetch_one("SELECT to_regclass('public.alpha_event_ledger')") == (None,):
        pytest.skip("alpha_event_ledger missing — run `sibyl db migrate`")
    # Require migration 040 (the rps columns).
    has_rps = instance.fetch_one(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'model_performance_series' AND column_name = 'rps'"
    )
    if has_rps is None:
        pytest.skip("model_performance_series.rps missing — run `sibyl db migrate` to 040")
    # Require migration 041 (the window_anchor natural key) for the idempotency test.
    has_anchor = instance.fetch_one(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'model_performance_series' AND column_name = 'window_anchor'"
    )
    if has_anchor is None:
        pytest.skip(
            "model_performance_series.window_anchor missing — run `sibyl db migrate` to 041"
        )
    return instance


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


def test_crypto_scoreboard_end_to_end_real_pg(db, tmp_path):
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    cfg = ScoreboardConfig(bootstrap_n=200, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'crypto', %s, '/tmp/p3a-integ', 'experimental') "
            "ON CONFLICT (model_id) DO NOTHING",
            (_MODEL_ID, _VERSION),
        )

        settlements: list[SettlementEvent] = []
        # Phase 1 — record the full ladder of every event (scan time).
        for ticker in _EVENTS:
            for suffix, prob, st, floor, cap, outcome in _BRACKETS:
                cid = f"{ticker}-{suffix}"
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
            ledger.mark_settled(
                ev, settle_reason="forecast"
            )  # back-fills in real PG, as the SWEEP does
            scoreboard.on_settlement(ev)  # reads real ledger → rps series + sidecar

        # A real RPS series row landed in PG.
        row = db.fetch_one_dict(
            "SELECT n_observations, n_events, rps, rps_ci_low, rps_ci_high, "
            "top1_hit_rate, top1_baseline, rank_ic, brier, metric_kind "
            "FROM model_performance_series WHERE model_id = %s "
            "ORDER BY computed_at DESC LIMIT 1",
            (_MODEL_ID,),
        )
        assert row is not None
        assert row["metric_kind"] == "rps"
        assert row["n_events"] == 2
        assert row["n_observations"] == 2  # events, NOT bracket rows
        assert row["rank_ic"] is None  # degenerate for a partition
        assert row["rps"] is not None
        assert 0.0 <= float(row["rps"]) <= 1.0
        assert float(row["rps"]) == pytest.approx(0.065, abs=1e-9)
        assert float(row["top1_baseline"]) == pytest.approx(1 / 3, abs=1e-9)
        assert row["brier"] is not None  # per-bracket DIAGNOSTIC populated

        # Portal sidecar written + RPS-shaped (NOT rank_ic).
        sidecar = tmp_path / "crypto" / "rolling_ic.jsonl"
        assert sidecar.is_file()
        last = json.loads(sidecar.read_text().splitlines()[-1])
        assert last["metric_kind"] == "rps"
        assert last["rps"] == pytest.approx(0.065, abs=1e-9)
        assert last["rank_ic"] is None
        assert last["n_observations"] == 2  # events
        assert last["ci_metric"] == "rps"
    finally:
        db.execute("DELETE FROM model_performance_series WHERE model_id = %s", (_MODEL_ID,))
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (_MODEL_ID,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (_MODEL_ID,))


_MODEL_ID_REPLAY = "crypto_p3a_integ_scoreboard_replay"


def test_crypto_rescore_same_events_no_duplicate_series_rows(db, tmp_path):
    """ADR-021 Phase-2 idempotency on the scalar/RPS path: re-running the
    subscriber over the SAME crypto events must NOT grow the longitudinal series.

    This matters MORE for crypto than NFL: the crypto branch's per-event dedup
    (``_scored_events``) is in-memory, so a FRESH subscriber (the restart-replay
    shape) re-scores every event. Each re-score computes over the same complete
    window → the SAME max(settled_at) anchor → ON CONFLICT DO UPDATE upserts the
    existing RPS row rather than appending a duplicate."""
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    def _sig(cid: str, prob: float) -> Signal:
        s = Signal(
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
        mint_signal_provenance(s, model_id=_MODEL_ID_REPLAY, model_version=_VERSION, regime_id="1")
        return s

    def _ev(sig: Signal, *, outcome: bool, st: str, floor, cap) -> SettlementEvent:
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

    def _counts() -> tuple[int, int]:
        total = db.fetch_one(
            "SELECT count(*) FROM model_performance_series WHERE model_id = %s",
            (_MODEL_ID_REPLAY,),
        )[0]
        distinct = db.fetch_one(
            "SELECT count(DISTINCT window_anchor) FROM model_performance_series "
            "WHERE model_id = %s",
            (_MODEL_ID_REPLAY,),
        )[0]
        return total, distinct

    cfg = ScoreboardConfig(bootstrap_n=40, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    settlements: list[SettlementEvent] = []
    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'crypto', %s, '/tmp/p3a-integ-replay', 'experimental') "
            "ON CONFLICT (model_id) DO NOTHING",
            (_MODEL_ID_REPLAY, _VERSION),
        )
        for ticker in _EVENTS:
            for suffix, prob, st, floor, cap, outcome in _BRACKETS:
                cid = f"{ticker}-{suffix}"
                sig = _sig(cid, prob)
                ledger.record_prediction(
                    sig,
                    market_price_cents=sig.price_cents,
                    event_ticker=scalar_bracket_event_id(cid),
                    horizon_bucket="1-4h",
                    strike_type=st,
                    floor_strike=floor,
                    cap_strike=cap,
                )
                settlements.append(_ev(sig, outcome=outcome, st=st, floor=floor, cap=cap))
        for ev in settlements:
            ledger.mark_settled(ev, settle_reason="forecast")
            scoreboard.on_settlement(ev)

        total_first, distinct_first = _counts()
        # Each event's completion created a NEW RPS point — the series GREW (one
        # per resolved event), NOT collapsed to a single row.
        assert total_first == len(_EVENTS)
        assert total_first == distinct_first  # every point a distinct window_anchor

        # Re-score with a FRESH subscriber (empty _scored_events) — the restart
        # replay. Each event is re-scored over the full window → same anchor → upsert.
        scoreboard2 = ScoreboardSubscriber(db=db, config=cfg)
        for ev in settlements:
            scoreboard2.on_settlement(ev)

        total_second, distinct_second = _counts()
        assert total_second == total_first, (
            "re-scoring the same crypto events DUPLICATED RPS rows "
            f"({total_first} → {total_second}) — window_anchor key not idempotent"
        )
        assert distinct_second == distinct_first
    finally:
        db.execute("DELETE FROM model_performance_series WHERE model_id = %s", (_MODEL_ID_REPLAY,))
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (_MODEL_ID_REPLAY,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (_MODEL_ID_REPLAY,))
