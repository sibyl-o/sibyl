"""Canonical context is journal identity, not callback-local reconstruction."""

import hashlib
import json
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.learning.durable_settlement import DurableSettlementBus
from sibyl.learning.settlement_bus import SettlementEvent


def event():
    return SettlementEvent(
        "KXTEST",
        0.6,
        True,
        40,
        "yes",
        "weather",
        datetime(2026, 9, 17, tzinfo=UTC),
        prediction_id="prediction-1",
        model_id="producer-model",
        model_version=7,
    )


class ContextSink:
    def __init__(self, result=True):
        self.result = result
        self.calls = []

    def on_settlement_delivery(self, value, context):
        self.calls.append((value, context))
        return self.result


@pytest.mark.parametrize("result,done", [(True, True), (False, False), (None, False), (1, False)])
def test_context_only_callback_requires_literal_true(tmp_path, result, done):
    bus = DurableSettlementBus(tmp_path / "journal.sqlite", scope="book/a", domains=["weather"])
    sub = ContextSink(result)
    bus.subscribe(sub, subscriber_id="effect/v1")
    try:
        receipt = bus.publish(event())
        bus.replay_pending()
        assert len(sub.calls) == 1
        value, context = sub.calls[0]
        assert context.event_key == receipt.event_key
        assert context.scope == "book/a"
        assert context.target_id == "effect/v1"
        assert context.channel == "settlement"
        assert context.producer_model_id == "producer-model"
        assert context.producer_model_version == 7
        assert context.recipient_generation is None
        assert context.schema_version == 1
        assert context.operation_key == ("book/a", receipt.event_key, "settlement", "effect/v1")
        expected = json.dumps(
            bus._payload(value), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        assert context.payload_digest == hashlib.sha256(expected.encode()).hexdigest()
        assert bus.stats()["durable_pending"] == (0 if done else 1)
        with pytest.raises(FrozenInstanceError):
            context.scope = "other"
    finally:
        bus.stop()


def test_restart_keeps_original_payload_and_context_when_publisher_time_changes(tmp_path):
    path = tmp_path / "journal.sqlite"
    bus = DurableSettlementBus(path, scope="book/a", domains=["weather"])
    sub = ContextSink(False)
    bus.subscribe(sub, subscriber_id="effect/v1")
    try:
        bus.publish(event())
        bus.replay_pending()
        assert len(sub.calls) == 1
        original = sub.calls[0]
    finally:
        bus.stop()
    bus = DurableSettlementBus(path, scope="book/a", domains=["weather"])
    sub = ContextSink()
    bus.subscribe(sub, subscriber_id="effect/v1")
    try:
        bus.publish(replace(event(), settled_at=event().settled_at + timedelta(days=1)))
        # Dispatch must use the stored admission, not a recomputation at callback time.
        bus.event_key = lambda *_: "wrong-recomputed-key"
        bus.replay_pending()
        assert sub.calls == [original]
        assert bus.stats()["durable_pending"] == 0
    finally:
        bus.stop()


def test_targets_channels_and_scopes_are_explicit_and_distinct(tmp_path):
    contexts = []
    for scope in ("book/a", "book/b"):
        bus = DurableSettlementBus(
            tmp_path / f"{scope[-1]}.sqlite", scope=scope, domains=["weather"]
        )
        first, second, measurement = ContextSink(), ContextSink(), ContextSink()
        bus.subscribe(first, subscriber_id="first/v1")
        bus.subscribe(second, subscriber_id="second/v1")
        bus.subscribe_measurement(measurement, subscriber_id="first/v1")
        try:
            bus.publish(event())
            bus.publish_measurement(event())
            bus.replay_pending()
            contexts.extend(s.calls[0][1] for s in (first, second, measurement))
        finally:
            bus.stop()
    assert len({c.operation_key for c in contexts}) == 6
    assert len({c.payload_digest for c in contexts}) == 1
    assert contexts[0].event_key == contexts[1].event_key
    assert contexts[0].event_key != contexts[2].event_key
    assert contexts[0].event_key != contexts[3].event_key


def test_new_callback_error_never_falls_back_and_old_callbacks_keep_semantics(tmp_path):
    class Broken(ContextSink):
        def on_settlement_delivery(self, value, context):
            self.calls.append(context)
            raise TypeError("inside effect, not a signature mismatch")

        def on_settlement_durable(self, value):
            raise AssertionError("must not retry a different method")

        def on_settlement(self, value):
            raise AssertionError("must not use legacy fallback")

    class OldDurable:
        def __init__(self):
            self.calls = []

        def on_settlement_durable(self, value):
            self.calls.append(value)
            return None

    class Legacy:
        def __init__(self):
            self.calls = []

        def on_settlement(self, value):
            self.calls.append(value)

    for number, sub in enumerate((Broken(), OldDurable(), Legacy())):
        bus = DurableSettlementBus(
            tmp_path / f"j{number}.sqlite", scope="book/a", domains=["weather"]
        )
        bus.subscribe(sub, subscriber_id="effect/v1")
        try:
            bus.publish(event())
            bus.replay_pending()
            assert len(sub.calls) == 1
            assert bus.stats()["durable_pending"] == (1 if number == 0 else 0)
        finally:
            bus.stop()


def test_remote_recovery_preserves_original_target_context(tmp_path):
    # Relay admits the same verified payload/key/targets; no new current-registry identity.
    bus = DurableSettlementBus(tmp_path / "source.sqlite", scope="book/a", domains=["weather"])
    bus.subscribe(ContextSink(), subscriber_id="effect/v1")
    try:
        receipt = bus.publish(event())
        targets = bus.publication_targets(receipt.event_key)
        payload = bus._sql.execute("SELECT payload FROM events").fetchone()[0]
    finally:
        bus.stop()
    recovered = DurableSettlementBus(
        tmp_path / "recovered.sqlite", scope="book/a", domains=["weather"]
    )
    sub = ContextSink()
    recovered.subscribe(sub, subscriber_id="effect/v1")
    try:
        recovered.admit(
            recovered._deserialize_event(json.loads(payload)),
            "settlement",
            remote=True,
            targets=targets,
        )
        recovered.replay_pending()
        assert len(sub.calls) == 1
        context = sub.calls[0][1]
        assert context.event_key == receipt.event_key
        assert context.target_id == targets[0]
        assert context.recipient_generation is None
    finally:
        recovered.stop()
