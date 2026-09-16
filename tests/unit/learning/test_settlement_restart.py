"""Pending deliveries survive restart without guessing their subscriber."""

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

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


class Subscriber:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.received = []

    def on_settlement(self, ev):
        self.received.append(ev)
        if self.fail:
            raise RuntimeError("temporary subscriber failure")


def test_restart_publish_preserves_unclaimed_pending_rows(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True))
    pending = event("pending")
    first.publish(pending)

    restarted = SettlementBus(persistence_path=path)
    restarted.publish(event("unrelated"))

    assert SettlementBus(persistence_path=path).replay_events() == [pending]


def test_inspecting_pending_events_does_not_acknowledge_delivery(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True))
    pending = event("pending")
    first.publish(pending)

    assert SettlementBus(persistence_path=path).replay_events() == [pending]
    assert SettlementBus(persistence_path=path).replay_events() == [pending]


def test_unreadable_snapshot_is_not_replaced_by_new_publication(tmp_path):
    path = tmp_path / "retry.jsonl"
    encoded = b"\xffpending unreadable evidence\n"
    path.write_bytes(encoded)
    restarted = SettlementBus(persistence_path=path)
    restarted.publish(event("unrelated"))
    assert path.read_bytes() == encoded
    assert restarted.stats()["persistence_read_failed"] == 1
    assert restarted.stats()["persistence_failures"] == 1


def test_snapshot_replace_failure_preserves_prior_disk_state_and_pending_memory(
    tmp_path, monkeypatch
):
    path = tmp_path / "retry.jsonl"
    bus = SettlementBus(persistence_path=path)
    bus.subscribe(Subscriber(fail=True))
    old, new = event("old"), event("new")
    bus.publish(old)
    previous = path.read_bytes()
    replace = Path.replace

    def failing_replace(self, target):
        if target == path:
            raise OSError("simulated atomic replacement failure")
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)
    bus.publish(new)
    assert path.read_bytes() == previous
    assert bus.retry_queue_depth == 2
    assert bus.stats()["persistence_failures"] == 1
    assert bus.replay_events() == [old, new]


def test_recovery_targets_only_explicit_subscriber_after_restart(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="ledger:nfl:v1")
    first.subscribe(Subscriber(), subscriber_id="sibling:nfl:v1")
    pending = event("pending")
    first.publish(pending)

    restarted = SettlementBus(persistence_path=path)
    target, sibling, measurement = Subscriber(), Subscriber(), Subscriber()
    # Registration order and Python class names do not determine identity.
    restarted.subscribe(sibling, subscriber_id="sibling:nfl:v1")
    restarted.subscribe(target, subscriber_id="ledger:nfl:v1")
    restarted.subscribe_measurement(measurement)
    assert target.received == []  # registration itself must not call a callback
    restarted.replay_pending()
    restarted.replay_pending()

    assert target.received == [pending]
    assert sibling.received == measurement.received == []
    assert SettlementBus(persistence_path=path).replay_events() == []


def test_unregistered_target_remains_pending_across_publish_and_restart(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="missing")
    pending = event("pending")
    first.publish(pending)

    restarted = SettlementBus(persistence_path=path)
    sibling = Subscriber()
    restarted.subscribe(sibling, subscriber_id="different")
    restarted.replay_pending()
    restarted.publish(event("new"))
    assert [ev.contract_id for ev in sibling.received] == ["new"]

    third = SettlementBus(persistence_path=path)
    target = Subscriber()
    third.subscribe(target, subscriber_id="missing")
    third.replay_pending()
    assert target.received == [pending]


def test_failed_recovery_keeps_attempt_budget_across_restarts(tmp_path):
    path = tmp_path / "retry.jsonl"
    pending = event("pending")
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="target")
    first.publish(pending)

    for attempt in (2, 3):
        restarted = SettlementBus(persistence_path=path)
        target = Subscriber(fail=True)
        restarted.subscribe(target, subscriber_id="target")
        restarted.replay_pending()
        assert target.received == [pending]
        assert json.loads(path.read_text())["attempt"] == attempt
    exhausted = SettlementBus(persistence_path=path)
    exhausted.subscribe(Subscriber(fail=True), subscriber_id="target")
    exhausted.replay_pending()
    assert path.read_text() == ""  # existing three-retry exhaustion policy


@pytest.mark.parametrize("identity", ["", "  ", " padded ", 12, True])
def test_invalid_subscriber_identity_is_rejected(identity):
    bus = SettlementBus()
    with pytest.raises(ValueError, match="subscriber_id"):
        bus.subscribe(Subscriber(), subscriber_id=identity)
    assert bus.subscriber_count == 0


def test_subscriber_identity_cannot_be_ambiguous():
    bus = SettlementBus()
    target = Subscriber()
    bus.subscribe(target, subscriber_id="target")
    with pytest.raises(ValueError, match="subscriber_id"):
        bus.subscribe(Subscriber(), subscriber_id="target")
    with pytest.raises(ValueError, match="subscriber"):
        bus.subscribe(target, subscriber_id="other")
    with pytest.raises(ValueError, match="subscriber"):
        bus.subscribe(target)
    assert bus.subscriber_count == 1


@pytest.mark.parametrize(
    "mutation",
    [
        {"subscriber_id": None},
        {"schema_version": 99},
        {"channel": "measurement"},
        {"attempt": 0},
        {"attempt": True},
        {"attempt": 4},
        {"event": {"contract_id": "incomplete"}},
    ],
)
def test_incompatible_records_are_retained_without_delivery(tmp_path, mutation):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="target")
    first.publish(event("pending"))
    row = json.loads(path.read_text())
    row.update(mutation)
    encoded = json.dumps(row) + "\n"
    path.write_text(encoded)
    restarted = SettlementBus(persistence_path=path)
    target = Subscriber()
    restarted.subscribe(target, subscriber_id="target")
    restarted.replay_pending()
    assert target.received == []
    assert path.read_text() == encoded
    assert restarted.stats()["unclaimed_pending"] == 1


def test_legacy_and_malformed_rows_do_not_hide_valid_targeted_rows(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="target")
    pending = event("pending")
    first.publish(pending)
    encoded = path.read_text()
    legacy = json.loads(encoded)
    for key in ("schema_version", "subscriber_id", "channel"):
        legacy.pop(key)
    preserved = "{not json\n" + json.dumps(legacy) + "\n"
    path.write_text(preserved + encoded)
    restarted = SettlementBus(persistence_path=path)
    target = Subscriber()
    restarted.subscribe(target, subscriber_id="target")
    restarted.replay_pending()
    assert target.received == [pending]
    assert path.read_text() == preserved
    assert restarted.replay_events() == [pending]  # readable legacy row


def test_recovery_capacity_defers_rows_without_overflow(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="target")
    first.publish(event("pending"))
    path.write_text(path.read_text() * 3)
    restarted = SettlementBus(persistence_path=path)
    restarted._MAX_RETRY_QUEUE = 1
    target = Subscriber()
    restarted.subscribe(target, subscriber_id="target")
    for remaining in (2, 1, 0):
        restarted.replay_pending()
        assert len(path.read_text().splitlines()) == remaining
    assert len(target.received) == 3
    assert restarted.total_overflow_drops == 0


def test_recovered_inflight_work_survives_concurrent_publication(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="target")
    pending = event("pending")
    first.publish(pending)
    restarted = SettlementBus(persistence_path=path)
    entered, release = threading.Event(), threading.Event()

    class ReentrantSubscriber(Subscriber):
        def on_settlement(self, ev):
            super().on_settlement(ev)
            if ev.contract_id == "pending":
                restarted.stats()
                restarted.replay_pending()
                entered.set()
                assert release.wait(3)

    target = ReentrantSubscriber()
    restarted.subscribe(target, subscriber_id="target")
    worker = threading.Thread(target=restarted.replay_pending, daemon=True)
    worker.start()
    try:
        assert entered.wait(1), "reentrant recovery callback deadlocked"
        restarted.replay_pending()  # concurrent call cannot claim it again
        restarted.publish(event("unrelated"))
        assert SettlementBus(persistence_path=path).replay_events() == [pending]
    finally:
        release.set()
        worker.join(1)
    assert not worker.is_alive()
    assert [ev.contract_id for ev in target.received] == ["pending", "unrelated"]
    assert path.read_text() == ""
