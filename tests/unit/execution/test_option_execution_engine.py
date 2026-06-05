"""Option Intent-Ack execution engine (Phase 3 / WS-D)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.execution.option_execution_engine import (
    ExecutionConfig,
    InMemoryIdempotencyStore,
    LegFill,
    OptionExecutionEngine,
    RiskVerdict,
    SqliteIdempotencyStore,
)
from sibyl.ipc.message import OptionIntent, OptionIntentLeg, to_json

_NOW = datetime(2026, 6, 5, 0, 0, 0, tzinfo=UTC)


def _leg(underlying: str = "SPY", qty: int = 1) -> OptionIntentLeg:
    return OptionIntentLeg(
        symbol="SPY250920P00450000",
        underlying=underlying,
        option_type="put",
        strike_cents=45000,
        expiry="2026-09-20",
        side="BUY",
        quantity=qty,
        limit_price_cents=800,
    )


def _intent(
    *,
    intent_id: str = "intent-1",
    valid_until: str = "2026-06-05T00:05:00.000000Z",
    spot_at_calc: int = 45500,
    legs: list[OptionIntentLeg] | None = None,
) -> OptionIntent:
    return OptionIntent(
        schema_version=1,
        intent_id=intent_id,
        idempotency_key="idem-1",
        leg_group_id="spy-overlay",
        legs=legs if legs is not None else [_leg()],
        book_sequence=7,
        spot_at_calc_cents=spot_at_calc,
        valid_until_ts=valid_until,
        created_at="2026-06-05T00:00:00.000000Z",
        source="equity_overlay_hedger",
    )


class _SpyBroker:
    """Records submissions; returns scripted LegFills."""

    def __init__(self, behavior: list[LegFill] | None = None) -> None:
        self.behavior = list(behavior) if behavior else None
        self.submitted: list[OptionIntentLeg] = []

    def __call__(self, leg: OptionIntentLeg, intent: OptionIntent) -> LegFill:
        self.submitted.append(leg)
        if self.behavior:
            return self.behavior.pop(0)
        return LegFill(
            accepted=True,
            broker_order_id=f"ord-{len(self.submitted)}",
            filled_quantity=leg.quantity,
        )


def _engine(
    *,
    risk=lambda i: RiskVerdict(approved=True),
    spot=lambda u: 45500,
    broker: _SpyBroker | None = None,
    store=None,
    config: ExecutionConfig | None = None,
    ipc_dir: str = "/tmp/unused",
    now: datetime = _NOW,
) -> tuple[OptionExecutionEngine, _SpyBroker]:
    b = broker or _SpyBroker()
    eng = OptionExecutionEngine(
        risk_check=risk,
        spot_provider=spot,
        broker_submit=b,
        store=store or InMemoryIdempotencyStore(),
        config=config,
        ipc_dir=ipc_dir,
        now_fn=lambda: now,
    )
    return eng, b


# ─────────────────────────────────────────────────────────────────────
# Gate ordering + fail-closed
# ─────────────────────────────────────────────────────────────────────


class TestGates:
    def test_happy_path_executes_and_acks_filled(self) -> None:
        eng, broker = _engine()
        ack = eng.process_intent(_intent())
        assert ack.status == "filled"
        assert ack.filled_quantity == 1
        assert ack.broker_order_ids == ["ord-1"]
        assert ack.reason == ""
        assert len(broker.submitted) == 1

    def test_expired_ttl_rejected_without_submit(self) -> None:
        # now (00:00) is AFTER valid_until (23:59 prior day)
        eng, broker = _engine()
        ack = eng.process_intent(_intent(valid_until="2026-06-04T23:59:00.000000Z"))
        assert ack.status == "expired"
        assert ack.reason == "ttl_expired"
        assert broker.submitted == []

    def test_unparseable_ttl_is_failclosed_expired(self) -> None:
        eng, broker = _engine()
        ack = eng.process_intent(_intent(valid_until="not-a-timestamp"))
        assert ack.status == "expired"
        assert broker.submitted == []

    def test_stale_spot_aborts_without_submit(self) -> None:
        # spot moved 45500 → 47000 ≈ 330bps > 200bps default
        eng, broker = _engine(spot=lambda u: 47000)
        ack = eng.process_intent(_intent(spot_at_calc=45500))
        assert ack.status == "rejected"
        assert ack.reason.startswith("stale_spot:")
        assert broker.submitted == []

    def test_missing_spot_is_failclosed_reject(self) -> None:
        eng, broker = _engine(spot=lambda u: None)
        ack = eng.process_intent(_intent())
        assert ack.status == "rejected"
        assert "no_spot_for_SPY" in ack.reason
        assert broker.submitted == []

    def test_small_spot_move_within_tolerance_executes(self) -> None:
        # 45500 → 45600 ≈ 22bps < 200bps
        eng, broker = _engine(spot=lambda u: 45600)
        ack = eng.process_intent(_intent())
        assert ack.status == "filled"
        assert len(broker.submitted) == 1

    def test_risk_block_rejected_with_reason_never_silent(self) -> None:
        eng, broker = _engine(
            risk=lambda i: RiskVerdict(approved=False, reason="KillSwitch:halted")
        )
        ack = eng.process_intent(_intent())
        assert ack.status == "rejected"
        assert ack.reason == "KillSwitch:halted"
        assert broker.submitted == []

    def test_gate_order_ttl_before_risk(self) -> None:
        # An expired intent must not even reach the risk check / broker.
        called = {"risk": False}

        def risk(i):
            called["risk"] = True
            return RiskVerdict(approved=True)

        eng, broker = _engine(risk=risk)
        eng.process_intent(_intent(valid_until="2020-01-01T00:00:00.000000Z"))
        assert called["risk"] is False
        assert broker.submitted == []


# ─────────────────────────────────────────────────────────────────────
# Multi-leg + partial fills
# ─────────────────────────────────────────────────────────────────────


class TestMultiLeg:
    def test_all_legs_submitted(self) -> None:
        eng, broker = _engine()
        ack = eng.process_intent(_intent(legs=[_leg("SPY", 1), _leg("SPY", 2)]))
        assert ack.status == "filled"
        assert len(broker.submitted) == 2
        assert ack.filled_quantity == 3
        assert ack.broker_order_ids == ["ord-1", "ord-2"]

    def test_partial_fill_surfaced_not_clean(self) -> None:
        broker = _SpyBroker(
            [
                LegFill(accepted=True, broker_order_id="ord-1", filled_quantity=1),
                LegFill(accepted=False, reason="venue_rejected_leg2"),
            ]
        )
        eng, _ = _engine(broker=broker)
        ack = eng.process_intent(_intent(legs=[_leg("SPY", 1), _leg("SPY", 1)]))
        assert ack.status == "partial"
        assert "venue_rejected_leg2" in ack.reason
        assert ack.filled_quantity == 1

    def test_all_legs_rejected_is_rejected_status(self) -> None:
        broker = _SpyBroker([LegFill(accepted=False, reason="no_liquidity")])
        eng, _ = _engine(broker=broker)
        ack = eng.process_intent(_intent())
        assert ack.status == "rejected"
        assert "no_liquidity" in ack.reason


# ─────────────────────────────────────────────────────────────────────
# Idempotency (exactly-once)
# ─────────────────────────────────────────────────────────────────────


class TestIdempotency:
    def test_second_process_does_not_resubmit(self) -> None:
        store = InMemoryIdempotencyStore()
        eng, broker = _engine(store=store)
        intent = _intent()
        first = eng.process_intent(intent)
        assert first.status == "filled"
        second = eng.process_intent(intent)
        assert second.reason == "idempotent_replay"
        assert second.status == "filled"  # replays the recorded terminal status
        assert len(broker.submitted) == 1  # NOT re-submitted

    def test_rejected_intent_not_retried(self) -> None:
        store = InMemoryIdempotencyStore()
        eng, broker = _engine(risk=lambda i: RiskVerdict(False, "blocked"), store=store)
        eng.process_intent(_intent())
        again = eng.process_intent(_intent())
        assert again.reason == "idempotent_replay"
        assert broker.submitted == []

    def test_correlation_id_echoed_on_ack(self) -> None:
        from dataclasses import replace

        eng, _ = _engine()
        ack = eng.process_intent(replace(_intent(), correlation_id="trace-7"))
        assert ack.correlation_id == "trace-7"


class TestSqliteStore:
    def test_persists_across_instances(self, tmp_path: Path) -> None:
        db = tmp_path / "intents.db"
        s1 = SqliteIdempotencyStore(db)
        assert s1.status_of("x") is None
        s1.record("x", "filled")
        # a fresh instance over the same file sees it (survives restart)
        assert SqliteIdempotencyStore(db).status_of("x") == "filled"

    def test_engine_with_sqlite_is_exactly_once(self, tmp_path: Path) -> None:
        store = SqliteIdempotencyStore(tmp_path / "i.db")
        eng, broker = _engine(store=store)
        eng.process_intent(_intent())
        eng.process_intent(_intent())
        assert len(broker.submitted) == 1


# ─────────────────────────────────────────────────────────────────────
# File IPC
# ─────────────────────────────────────────────────────────────────────


class TestFileIpc:
    def test_process_pending_reads_intents_writes_acks(self, tmp_path: Path) -> None:
        (tmp_path / "order_intent_intent-1.json").write_text(to_json(_intent(intent_id="intent-1")))
        (tmp_path / "order_intent_intent-2.json").write_text(to_json(_intent(intent_id="intent-2")))
        eng, broker = _engine(ipc_dir=str(tmp_path))
        acks = eng.process_pending()
        assert len(acks) == 2
        for iid in ("intent-1", "intent-2"):
            ackfile = tmp_path / f"order_ack_{iid}.json"
            assert ackfile.is_file()
            data = json.loads(ackfile.read_text())
            assert data["intent_id"] == iid
            assert data["status"] == "filled"
        assert len(broker.submitted) == 2

    def test_corrupt_intent_file_skipped(self, tmp_path: Path) -> None:
        (tmp_path / "order_intent_bad.json").write_text("{ truncated")
        (tmp_path / "order_intent_good.json").write_text(to_json(_intent(intent_id="good")))
        eng, broker = _engine(ipc_dir=str(tmp_path))
        acks = eng.process_pending()
        assert [a.intent_id for a in acks] == ["good"]

    def test_intent_file_left_in_place_idempotent_resweep(self, tmp_path: Path) -> None:
        (tmp_path / "order_intent_i.json").write_text(to_json(_intent(intent_id="i")))
        eng, broker = _engine(ipc_dir=str(tmp_path))
        eng.process_pending()
        eng.process_pending()  # second sweep: intent file still there...
        assert (tmp_path / "order_intent_i.json").is_file()
        assert len(broker.submitted) == 1  # ...but not re-executed (idempotent)
