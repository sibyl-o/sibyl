"""Real-PG end-to-end for the ADR-021 PR-2 scoreboard (NFL slice).

The full spine against devdb: mint provenance → ``record_prediction`` (open
``alpha_event_ledger`` row) → settlement → ``AlphaEventLedger.on_settlement``
back-fills the row → ``ScoreboardSubscriber.on_settlement`` reads the real
ledger, computes the metrics, writes a real ``model_performance_series`` row +
the portal ``data/nfl/rolling_ic.jsonl`` sidecar.

Lives under ``tests/integration/`` (NOT ``tests/unit/monitoring/``) because the
monitoring unit conftest deliberately redirects the DB to a dead port to keep
monitoring unit tests hermetic; integration tests legitimately hit real PG via
``SibylDatabase.from_env()``. Self-seeds a temporary ``model_registry`` row so
the ledger FK is satisfiable (devdb's registry may be empty) and cleans up
everything it writes. Skips if devdb is unavailable.

Run: ``uv run pytest tests/integration/settlement/test_scoreboard_pg.py -m integration -o "addopts=" -q``
(the worktree's alembic must be at 039 — ``sibyl db migrate``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger, mint_signal_provenance
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.monitoring.scoreboard import ScoreboardConfig, ScoreboardSubscriber
from sibyl.monitoring.scoreboard_metrics import rank_ic
from sibyl.trading.signal import Signal

pytestmark = [pytest.mark.integration, pytest.mark.db]

_MODEL_ID = "nfl_p2_integ_scoreboard"
_VERSION = 1
# probs [.7,.6,.4,.3], outcomes [Y,Y,N,N] → Brier = 0.125, hit-rate = 1.0.
_FIXTURE = [
    ("KXNFLGAME-P2INTEG-0", 0.7, 60, True, 400),
    ("KXNFLGAME-P2INTEG-1", 0.6, 55, True, 300),
    ("KXNFLGAME-P2INTEG-2", 0.4, 45, False, 100),
    ("KXNFLGAME-P2INTEG-3", 0.3, 40, False, 50),
]


@pytest.fixture
def db():
    """Live PG fixture from sibyl.db (reads the real env, not the unit redirect)."""
    try:
        from sibyl.db import SibylDatabase
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"sibyl.db import failed: {e}")
    try:
        instance = SibylDatabase.from_env()
        instance.fetch_one("SELECT 1")
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"devdb unavailable: {e}")
    # Require migration 039 (the ledger tables) — skip with a clear message if not.
    if instance.fetch_one("SELECT to_regclass('public.alpha_event_ledger')") == (None,):
        pytest.skip("alpha_event_ledger missing — run `sibyl db migrate` to 039")
    # Require migration 041 (the window_anchor natural key) for the idempotency test.
    if (
        instance.fetch_one(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'model_performance_series' AND column_name = 'window_anchor'"
        )
        is None
    ):
        pytest.skip(
            "model_performance_series.window_anchor missing — run `sibyl db migrate` to 041"
        )
    return instance


def _signal(cid: str, prob: float, market: int) -> Signal:
    sig = Signal(
        contract_id=cid,
        side=Side.YES,
        quantity=10,
        price_cents=market,
        edge_cents=round(prob * 100) - market,
        model_prob=prob,
        confidence=0.8,
        strategy="directional",
        domain="nfl",
        metadata={},
    )
    mint_signal_provenance(sig, model_id=_MODEL_ID, model_version=_VERSION, regime_id="1")
    return sig


def _settlement(sig: Signal, *, outcome: bool, pnl: int) -> SettlementEvent:
    m = sig.metadata
    return SettlementEvent(
        contract_id=sig.contract_id,
        predicted_prob=sig.model_prob,
        outcome=outcome,
        realized_pnl_cents=pnl,
        side=sig.side.value,
        domain="nfl",
        settled_at=datetime.now(UTC),
        prediction_id=m.get("prediction_id"),
        model_id=m.get("model_id"),
        model_version=m.get("model_version"),
        opened_at=sig.created_at,
        entry_price_cents=sig.price_cents,
        edge_cents=sig.edge_cents,
        regime_id=m.get("regime_id"),
        cost_cents=None,  # the live NFL state: publish carries NULL → gross-labelled
    )


def test_scoreboard_end_to_end_real_pg(db, tmp_path):
    cfg = ScoreboardConfig(bootstrap_n=200, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg)
    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'nfl', %s, '/tmp/p2-integ', 'experimental') "
            "ON CONFLICT (model_id) DO NOTHING",
            (_MODEL_ID, _VERSION),
        )
        for cid, prob, market, outcome, pnl in _FIXTURE:
            sig = _signal(cid, prob, market)
            ledger.record_prediction(sig, market_price_cents=market)
            ev = _settlement(sig, outcome=outcome, pnl=pnl)
            ledger.on_settlement(ev)  # back-fills the open row in real PG
            scoreboard.on_settlement(ev)  # reads real ledger → series + sidecar

        # A real series row landed in PG with the hand-checked headline.
        row = db.fetch_one_dict(
            "SELECT n_observations, brier, rank_ic, metric_kind, "
            "realized_return_after_costs, log_loss, calibration_mae, hit_rate "
            "FROM model_performance_series WHERE model_id = %s "
            "ORDER BY computed_at DESC LIMIT 1",
            (_MODEL_ID,),
        )
        assert row is not None
        assert row["n_observations"] == 4
        assert row["brier"] == pytest.approx(0.125, abs=1e-9)
        assert row["metric_kind"] == "brier"
        assert row["hit_rate"] == pytest.approx(1.0)
        # All costs NULL → net is NULL (gross-labelled), NEVER zero-costed.
        assert row["realized_return_after_costs"] is None

        # The portal sidecar was written + is renderable (computed_at + rank_ic).
        sidecar = tmp_path / "nfl" / "rolling_ic.jsonl"
        assert sidecar.is_file()
        last = json.loads(sidecar.read_text().splitlines()[-1])
        assert last["n_observations"] == 4
        assert last["brier"] == pytest.approx(0.125, abs=1e-9)
        probs = [p for _c, p, _m, _o, _pl in _FIXTURE]
        outs = [1.0 if o else 0.0 for _c, _p, _m, o, _pl in _FIXTURE]
        assert last["rank_ic"] == pytest.approx(rank_ic(probs, outs))
    finally:
        db.execute("DELETE FROM model_performance_series WHERE model_id = %s", (_MODEL_ID,))
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (_MODEL_ID,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (_MODEL_ID,))


_MODEL_ID_REPLAY = "nfl_p2_integ_scoreboard_replay"


def test_rescore_same_settlements_no_duplicate_series_rows(db, tmp_path):
    """ADR-021 Phase-2 idempotency: re-running the subscriber over the SAME
    settlement set must NOT grow the longitudinal series (window_anchor natural
    key → ON CONFLICT DO UPDATE), even though the in-process ``_seen`` dedup is
    bypassed by a fresh subscriber (the exact restart-replay shape: PgEventBus
    replays the last 24h after a restart with an empty seen-set).

    The first pass delivers 4 settlements incrementally, so the series grows to N
    distinct ``window_anchor`` points (one per genuine new settlement — the series
    is NOT collapsed to one row). The re-score (fresh subscriber, same ledger
    state) re-computes each settlement over the now-complete window → the SAME
    max(settled_at) anchor → upserts the existing row. Row count is unchanged and
    every row still has a distinct window_anchor (no duplicate)."""

    def _sig(cid: str, prob: float, market: int) -> Signal:
        s = Signal(
            contract_id=cid,
            side=Side.YES,
            quantity=10,
            price_cents=market,
            edge_cents=round(prob * 100) - market,
            model_prob=prob,
            confidence=0.8,
            strategy="directional",
            domain="nfl",
            metadata={},
        )
        mint_signal_provenance(s, model_id=_MODEL_ID_REPLAY, model_version=_VERSION, regime_id="1")
        return s

    def _ev(sig: Signal, *, outcome: bool, pnl: int) -> SettlementEvent:
        m = sig.metadata
        return SettlementEvent(
            contract_id=sig.contract_id,
            predicted_prob=sig.model_prob,
            outcome=outcome,
            realized_pnl_cents=pnl,
            side=sig.side.value,
            domain="nfl",
            settled_at=datetime.now(UTC),
            prediction_id=m.get("prediction_id"),
            model_id=m.get("model_id"),
            model_version=m.get("model_version"),
            opened_at=sig.created_at,
            entry_price_cents=sig.price_cents,
            edge_cents=sig.edge_cents,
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
    events: list[SettlementEvent] = []
    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'nfl', %s, '/tmp/p2-integ-replay', 'experimental') "
            "ON CONFLICT (model_id) DO NOTHING",
            (_MODEL_ID_REPLAY, _VERSION),
        )
        # First pass — incremental settlements grow the series.
        for cid, prob, market, outcome, pnl in _FIXTURE:
            sig = _sig(cid, prob, market)
            ledger.record_prediction(sig, market_price_cents=market)
            ev = _ev(sig, outcome=outcome, pnl=pnl)
            ledger.on_settlement(ev)
            scoreboard.on_settlement(ev)
            events.append(ev)

        total_first, distinct_first = _counts()
        # Genuinely-new settlements each created a NEW point — the longitudinal
        # series GREW (one per settlement), it is NOT collapsed to a single row.
        assert total_first == len(_FIXTURE)
        # Every row has a distinct window_anchor (the series genuinely grew).
        assert total_first == distinct_first

        # Re-score with a FRESH subscriber (empty _seen) over the SAME settlements
        # — the restart-replay shape. Each re-delivery upserts onto an existing
        # window_anchor row instead of appending a duplicate.
        scoreboard2 = ScoreboardSubscriber(db=db, config=cfg)
        for ev in events:
            scoreboard2.on_settlement(ev)

        total_second, distinct_second = _counts()
        assert total_second == total_first, (
            "re-scoring the same settlement set DUPLICATED longitudinal rows "
            f"({total_first} → {total_second}) — window_anchor key not idempotent"
        )
        assert distinct_second == distinct_first
    finally:
        db.execute("DELETE FROM model_performance_series WHERE model_id = %s", (_MODEL_ID_REPLAY,))
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (_MODEL_ID_REPLAY,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (_MODEL_ID_REPLAY,))


# Panel review #1118 finding (a): "bus order guarantees CALL order, not DB commit
# visibility — could the scoreboard read a not-yet-committed ledger row and lag by
# one settlement?" This isolates the exact case GLM asked for: ONE settlement, a
# model with NO prior history, delivered through the REAL SettlementBus in factory
# subscribe-order (ledger FIRST, scoreboard SECOND). If the scoreboard's
# cross-connection SELECT could NOT see the ledger's just-committed back-fill, it
# would compute n_observations==0 (no row) and write nothing. Asserting
# n_observations==1 proves the commit is visible — there is no lag-by-one. (Why it
# holds: SibylDatabase.execute() commits before returning the connection to the
# pool, so by the time publish() advances to the scoreboard the UPDATE is durable
# and READ COMMITTED sees it on any pooled connection.)
_MODEL_ID_SINGLE = "nfl_p2_integ_scoreboard_single"


def test_single_settlement_visible_through_bus(db, tmp_path):
    from sibyl.learning.settlement_bus import SettlementBus

    cfg = ScoreboardConfig(bootstrap_n=50, data_root=tmp_path)
    ledger = AlphaEventLedger(db=db)
    scoreboard = ScoreboardSubscriber(db=db, config=cfg, ledger=ledger)

    bus = SettlementBus()  # persistence_path=None → no replay, hermetic
    # Factory subscribe-order: ledger MUST precede scoreboard.
    bus.subscribe(ledger)
    bus.subscribe(scoreboard)

    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'nfl', %s, '/tmp/p2-integ-single', 'experimental') "
            "ON CONFLICT (model_id) DO NOTHING",
            (_MODEL_ID_SINGLE, _VERSION),
        )
        sig = Signal(
            contract_id="KXNFLGAME-P2SINGLE-0",
            side=Side.YES,
            quantity=10,
            price_cents=60,
            edge_cents=10,
            model_prob=0.7,
            confidence=0.8,
            strategy="directional",
            domain="nfl",
            metadata={},
        )
        mint_signal_provenance(
            sig, model_id=_MODEL_ID_SINGLE, model_version=_VERSION, regime_id="1"
        )
        ledger.record_prediction(sig, market_price_cents=60)

        ev = SettlementEvent(
            contract_id=sig.contract_id,
            predicted_prob=sig.model_prob,
            outcome=True,
            realized_pnl_cents=400,
            side=sig.side.value,
            domain="nfl",
            settled_at=datetime.now(UTC),
            prediction_id=sig.metadata.get("prediction_id"),
            model_id=sig.metadata.get("model_id"),
            model_version=sig.metadata.get("model_version"),
            opened_at=sig.created_at,
            entry_price_cents=sig.price_cents,
            edge_cents=sig.edge_cents,
            regime_id=sig.metadata.get("regime_id"),
            cost_cents=None,
        )
        # ONE publish through the real bus: ledger back-fills (+commits), then the
        # scoreboard reads — across the pool — and MUST see the one settled row.
        bus.publish(ev)

        assert scoreboard.last_result is not None, "scoreboard never computed a point"
        assert scoreboard.last_result.signal.n == 1, (
            "scoreboard did not see the just-committed ledger back-fill "
            "(commit-visibility lag-by-one)"
        )
        row = db.fetch_one_dict(
            "SELECT n_observations FROM model_performance_series "
            "WHERE model_id = %s ORDER BY computed_at DESC LIMIT 1",
            (_MODEL_ID_SINGLE,),
        )
        assert row is not None and row["n_observations"] == 1
    finally:
        db.execute("DELETE FROM model_performance_series WHERE model_id = %s", (_MODEL_ID_SINGLE,))
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (_MODEL_ID_SINGLE,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (_MODEL_ID_SINGLE,))
