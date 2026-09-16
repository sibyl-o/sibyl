"""Retries may reenter the bus without deadlock or disappearing from snapshots."""

import json
import threading
from datetime import UTC, datetime

from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent


def event(contract_id):
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=0.6,
        outcome=True,
        realized_pnl_cents=10,
        side="yes",
        domain="nfl",
        settled_at=datetime.now(UTC),
    )


def test_retry_callback_can_read_statistics():
    bus = SettlementBus()
    seen = []

    class Subscriber:
        def on_settlement(self, ev):
            seen.append(ev.contract_id)
            if len(seen) == 1:
                raise RuntimeError("temporary failure")
            bus.stats()

    bus.subscribe(Subscriber())
    bus.publish(event("old"))
    worker = threading.Thread(target=bus.publish, args=(event("new"),), daemon=True)
    worker.start()
    worker.join(timeout=1)
    assert not worker.is_alive(), "retry callback deadlocked on bus.stats()"
    assert seen == ["old", "old", "new"]
    assert bus.retry_queue_depth == 0


def test_retry_can_publish_without_redelivering_its_claimed_batch():
    bus = SettlementBus()
    seen = []

    class Subscriber:
        def on_settlement(self, ev):
            seen.append(ev.contract_id)
            if len(seen) == 1:
                raise RuntimeError("temporary failure")
            if ev.contract_id == "old":
                bus.publish(event("nested"))

    bus.subscribe(Subscriber())
    bus.publish(event("old"))
    worker = threading.Thread(target=bus.publish, args=(event("new"),), daemon=True)
    worker.start()
    worker.join(timeout=1)
    assert not worker.is_alive(), "retry callback deadlocked on nested publication"
    assert seen == ["old", "old", "nested", "new"]


def test_concurrent_publish_keeps_inflight_retry_on_disk(tmp_path):
    path = tmp_path / "retry.jsonl"
    bus = SettlementBus(persistence_path=path)
    entered = threading.Event()
    release = threading.Event()
    seen = []

    class Subscriber:
        def on_settlement(self, ev):
            seen.append(ev.contract_id)
            if len(seen) == 1:
                raise RuntimeError("temporary failure")
            if ev.contract_id == "old":
                entered.set()
                assert release.wait(timeout=3)

    bus.subscribe(Subscriber())
    bus.publish(event("old"))
    drainer = threading.Thread(target=bus.publish, args=(event("trigger"),), daemon=True)
    drainer.start()
    assert entered.wait(timeout=1)
    concurrent = threading.Thread(target=bus.publish, args=(event("new"),), daemon=True)
    try:
        concurrent.start()
        concurrent.join(timeout=1)
        assert not concurrent.is_alive(), "slow retry blocked another publisher"
        persisted = [json.loads(line) for line in path.read_text().splitlines()]
        assert [row["event"]["contract_id"] for row in persisted] == ["old"]
        assert seen.count("old") == 2
    finally:
        release.set()
        drainer.join(timeout=1)
        concurrent.join(timeout=1)
    assert not drainer.is_alive()
    assert path.read_text() == ""


def test_failed_retry_keeps_exactly_one_pending_delivery(tmp_path):
    bus = SettlementBus(persistence_path=tmp_path / "retry.jsonl")

    class Subscriber:
        def on_settlement(self, ev):
            if ev.contract_id == "old":
                raise RuntimeError("still unavailable")

    bus.subscribe(Subscriber())
    bus.publish(event("old"))
    bus.publish(event("trigger"))
    rows = [json.loads(line) for line in (tmp_path / "retry.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["event"]["contract_id"] == "old"
    assert rows[0]["attempt"] == 2
