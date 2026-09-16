"""Pending deliveries survive restart without guessing their subscriber."""

import json
import threading
from dataclasses import replace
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


def test_malformed_outcome_cannot_turn_into_a_win_for_real_calibration(tmp_path):
    from sibyl.learning.calibration import BayesianCalibrationTracker

    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="calibration")
    first.publish(event("pending"))
    row = json.loads(path.read_text())
    row["event"]["outcome"] = "false"  # truthy JSON string, not a boolean loss
    malformed = json.dumps(row) + "\n"
    row["event"]["outcome"] = False
    path.write_text(malformed + json.dumps(row) + "\n")

    restarted = SettlementBus(persistence_path=path)
    tracker = BayesianCalibrationTracker()
    restarted.subscribe(tracker, subscriber_id="calibration")
    restarted.replay_pending()
    restarted.replay_pending()

    assert tracker.buckets[6] == {"alpha": 2.0, "beta": 3.0}
    assert tracker.n_updates == 1
    assert path.read_text() == malformed


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("outcome", 0),
        ("outcome", "false"),
        ("side_known", "false"),
        ("predicted_prob", True),
        ("predicted_prob", "0.6"),
        ("predicted_prob", -0.1),
        ("predicted_prob", 1.1),
        ("predicted_prob", float("nan")),
        ("predicted_prob", float("inf")),
        ("realized_pnl_cents", "not cents"),
        ("realized_pnl_cents", True),
        ("realized_pnl_cents", 1.2),
        ("contract_id", ""),
        ("contract_id", 42),
        ("domain", "  "),
        ("domain", []),
        ("side", None),
        ("side", ""),
        ("settled_at", "not a timestamp"),
        ("settled_at", "2026-09-16T01:02:03"),
        ("settled_at", None),
        ("opened_at", "2026-09-16T01:02:03"),
        ("entry_price_cents", "25"),
        ("cost_cents", True),
        ("edge_cents", 1.2),
        ("model_version", True),
        ("model_version", -1),
        ("model_id", []),
        ("trace_id", 32),
        ("prediction_id", 21),
        ("regime_id", []),
        ("strike_type", False),
        ("floor_strike", "100"),
        ("cap_strike", float("inf")),
        ("realized_value", float("nan")),
    ],
)
def test_malformed_event_scalars_stay_pending_without_delivery(tmp_path, field, value):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="target")
    first.publish(event("pending"))
    row = json.loads(path.read_text())
    row["event"][field] = value
    encoded = json.dumps(row) + "\n"
    path.write_text(encoded)
    restarted = SettlementBus(persistence_path=path)
    target = Subscriber()
    restarted.subscribe(target, subscriber_id="target")
    restarted.replay_pending()
    assert target.received == []
    assert restarted.stats()["unclaimed_pending"] == 1
    assert path.read_text() == encoded


def test_legacy_naive_timestamp_remains_inspectable_without_delivery(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True))
    first.publish(event("pending"))
    row = json.loads(path.read_text())
    row.pop("schema_version")
    row["event"]["settled_at"] = "2026-09-16T01:02:03"
    path.write_text(json.dumps(row) + "\n")
    restarted = SettlementBus(persistence_path=path)
    assert restarted.replay_events()[0].settled_at == datetime(2026, 9, 16, 1, 2, 3)
    restarted.replay_pending()
    assert len(path.read_text().splitlines()) == 1


def test_valid_optional_fields_survive_targeted_recovery(tmp_path):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="target")
    pending = replace(
        event("pending"),
        predicted_prob=0,
        outcome=False,
        realized_pnl_cents=-100,
        side_known=False,
        trace_id="trace",
        prediction_id="prediction",
        model_id="model",
        model_version=0,
        opened_at=datetime(2026, 9, 15, tzinfo=UTC),
        entry_price_cents=25,
        edge_cents=-2,
        cost_cents=0,
        regime_id="regime",
        strike_type="between",
        floor_strike=-2,
        cap_strike=0.5,
        realized_value=-1.0,
        quantity=25,
    )
    first.publish(pending)
    restarted = SettlementBus(persistence_path=path)
    target = Subscriber()
    restarted.subscribe(target, subscriber_id="target")
    restarted.replay_pending()
    assert target.received == [pending]
    assert path.read_text() == ""


def test_live_trader_unclassified_side_recovers_for_money_but_not_calibration(tmp_path):
    from sibyl.execution.live_trader import LiveTrader
    from sibyl.learning.calibration import BayesianCalibrationTracker

    # LiveTrader._settle_expired keeps counting/PnL events when an old signal
    # checkpoint lacks a side and this actual inference helper cannot recover it.
    trader = LiveTrader.__new__(LiveTrader)
    contract_id = "123456789012345678901234567890"  # non-KX binary token ID
    side = trader._infer_side_from_contract(contract_id, "crypto") or ""
    pending = replace(
        event(contract_id),
        domain="crypto",
        side=side,
        side_known=bool(side),
        realized_pnl_cents=-300,
    )
    assert pending.side == "" and pending.side_known is False
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="money")
    first.subscribe(Subscriber(fail=True), subscriber_id="calibration")
    first.publish(pending)

    restarted = SettlementBus(persistence_path=path)
    money, calibration = Subscriber(), BayesianCalibrationTracker()
    restarted.subscribe(money, subscriber_id="money")
    restarted.subscribe(calibration, subscriber_id="calibration")
    restarted.replay_pending()
    restarted.replay_pending()
    assert money.received == [pending]
    assert money.received[0].realized_pnl_cents == -300
    assert calibration.n_updates == 0  # unknown side cannot support a probability update
    assert path.read_text() == ""


@pytest.mark.parametrize(
    "fields",
    [
        {"side": ""},  # omitted side_known means known by the legacy default
        {"side": "", "side_known": True},
        {"side": "", "side_known": None},
        {"side": "", "side_known": 0},
        {"side": "", "side_known": "false"},
        {"side": "  ", "side_known": False},
        {"side": None, "side_known": False},
    ],
)
def test_blank_side_requires_explicit_false_unknown_marker(tmp_path, fields):
    path = tmp_path / "retry.jsonl"
    first = SettlementBus(persistence_path=path)
    first.subscribe(Subscriber(fail=True), subscriber_id="target")
    first.publish(event("pending"))
    row = json.loads(path.read_text())
    row["event"].pop("side_known")
    row["event"].update(fields)
    encoded = json.dumps(row) + "\n"
    path.write_text(encoded)
    restarted = SettlementBus(persistence_path=path)
    target = Subscriber()
    restarted.subscribe(target, subscriber_id="target")
    restarted.replay_pending()
    assert target.received == []
    assert path.read_text() == encoded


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
