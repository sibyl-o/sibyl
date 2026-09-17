"""Effect persistence failure must remain pending on the real delivery journal."""

import copy
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.learning.durable_settlement import DurableSettlementBus
from sibyl.learning.lessons_settlement_writeback import LessonsWritebackSubscriber
from sibyl.learning.model_tracker import PerModelTracker
from sibyl.learning.persistent_calibration_subscriber import PersistentCalibrationSubscriber
from sibyl.learning.settlement_bus import SettlementEvent


def event():
    return SettlementEvent(
        "WX-1", 0.7, True, -2000, "yes", "weather", datetime(2026, 9, 17, tzinfo=UTC)
    )


def bus_for(path, subscriber):
    bus = DurableSettlementBus(path, scope="paper/weather", domains=["weather"])
    bus.subscribe(subscriber, subscriber_id="effect/v1")
    return bus


def fail_replace(monkeypatch, path):
    import sibyl.atomic_io as io

    original = io.os.replace

    def fail(src, dst):
        if str(dst) == str(path):
            raise OSError("injected atomic commit failure")
        return original(src, dst)

    monkeypatch.setattr(io.os, "replace", fail)


@pytest.mark.parametrize("side_known", [True, False])
@pytest.mark.parametrize("restart", [True, False])
def test_tracker_failed_save_retries_without_poisoned_seen_or_money(
    tmp_path, monkeypatch, side_known, restart
):
    path = tmp_path / "metrics.json"
    tracker = PerModelTracker(persist_path=path)
    seed = replace(event(), contract_id="seed")
    tracker.on_settlement(seed)
    before = path.read_bytes()
    before_metrics = copy.deepcopy(tracker.get_metrics("weather"))
    value = replace(event(), side_known=side_known)
    bus = bus_for(tmp_path / "journal.sqlite", tracker)
    try:
        with monkeypatch.context() as patch:
            fail_replace(patch, path)
            bus.publish(value)
            bus.replay_pending()
            assert bus.stats()["durable_pending"] == 1
            assert path.read_bytes() == before
            assert tracker.get_metrics("weather") == before_metrics
        if restart:
            bus.stop()
            tracker = PerModelTracker(persist_path=path)
            bus = bus_for(tmp_path / "journal.sqlite", tracker)
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 0
        restored = PerModelTracker.load(path)
        metrics = restored.get_metrics("weather")
        assert metrics.realized_pnl_cents == -4000
        assert metrics.n_predictions == (2 if side_known else 1)
        assert tracker.get_metrics("weather") == metrics
    finally:
        bus.stop()
    # Successful effect survives restart and repeated delivery under existing dedup key.
    recovered = PerModelTracker(persist_path=path)
    bus = bus_for(tmp_path / "repeated.sqlite", recovered)
    try:
        bus.publish(value)
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 0
        assert recovered.get_metrics("weather") == metrics
    finally:
        bus.stop()


def test_tracker_missing_path_or_corrupt_hydration_stays_pending(tmp_path):
    path = tmp_path / "metrics.json"
    path.write_text("broken")
    for index, tracker in enumerate([PerModelTracker(), PerModelTracker(persist_path=path)]):
        bus = bus_for(tmp_path / f"journal{index}.sqlite", tracker)
        try:
            bus.publish(event())
            bus.replay_pending()
            assert bus.stats()["durable_pending"] == 1
            assert tracker.get_metrics("weather") is None
            assert path.read_text() == "broken"
            if index:
                PerModelTracker().save(path)
                bus.replay_pending()
                assert bus.stats()["durable_pending"] == 0
                assert PerModelTracker.load(path).get_metrics("weather").realized_pnl_cents == -2000
        finally:
            bus.stop()


@pytest.mark.parametrize("restart", [True, False])
def test_calibration_failed_save_does_not_mutate_nested_buckets_then_retries(
    tmp_path, monkeypatch, restart
):
    model = SimpleNamespace(calibration_tracker=BayesianCalibrationTracker())
    plugin = SimpleNamespace(get_model=lambda: model)
    sub = PersistentCalibrationSubscriber({"weather": plugin}, data_dir=tmp_path)
    sub.on_settlement(replace(event(), contract_id="seed"))
    path = tmp_path / "calibration/weather.json"
    before = path.read_bytes()
    old_tracker = model.calibration_tracker
    buckets = copy.deepcopy(old_tracker.buckets)
    bus = bus_for(tmp_path / "journal.sqlite", sub)
    try:
        with monkeypatch.context() as patch:
            fail_replace(patch, path)
            bus.publish(event())
            bus.replay_pending()
            assert bus.stats()["durable_pending"] == 1
            assert model.calibration_tracker is old_tracker
            assert old_tracker.n_updates == 1
            assert old_tracker.buckets == buckets
            assert path.read_bytes() == before
        if restart:
            bus.stop()
            model = SimpleNamespace(calibration_tracker=None)
            sub = PersistentCalibrationSubscriber(
                {"weather": SimpleNamespace(get_model=lambda: model)}, data_dir=tmp_path
            )
            bus = bus_for(tmp_path / "journal.sqlite", sub)
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 0
        assert model.calibration_tracker.n_updates == 2
        assert old_tracker.buckets == buckets
        assert BayesianCalibrationTracker.load(path).n_updates == 2
    finally:
        bus.stop()
    restored_model = SimpleNamespace(calibration_tracker=None)
    recovered = PersistentCalibrationSubscriber(
        {"weather": SimpleNamespace(get_model=lambda: restored_model)}, data_dir=tmp_path
    )
    bus = bus_for(tmp_path / "journal.sqlite", recovered)
    try:
        bus.replay_pending()
        assert restored_model.calibration_tracker.n_updates == 2
        assert bus.stats()["durable_pending"] == 0
    finally:
        bus.stop()


@pytest.mark.parametrize("failure", ["get_model", "corrupt"])
def test_calibration_load_failure_is_retryable_not_unsupported_skip(tmp_path, failure):
    model = SimpleNamespace(calibration_tracker=None)
    unavailable = [failure == "get_model"]

    def get_model():
        if unavailable[0]:
            raise RuntimeError("model temporarily unavailable")
        return model

    path = tmp_path / "calibration/weather.json"
    path.parent.mkdir()
    if failure == "corrupt":
        path.write_text("broken")
    sub = PersistentCalibrationSubscriber(
        {"weather": SimpleNamespace(get_model=get_model)}, data_dir=tmp_path
    )
    bus = bus_for(tmp_path / "journal.sqlite", sub)
    try:
        bus.publish(event())
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 1
        unavailable[0] = False
        if failure == "corrupt":
            BayesianCalibrationTracker().save(path)
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 0
        assert BayesianCalibrationTracker.load(path).n_updates == 1
    finally:
        bus.stop()


@pytest.mark.parametrize("reason", ["unsupported_model", "unknown_side"])
def test_calibration_explicit_non_learning_skip_is_counted(tmp_path, reason):
    model = (
        SimpleNamespace()
        if reason == "unsupported_model"
        else SimpleNamespace(calibration_tracker=None)
    )
    sub = PersistentCalibrationSubscriber(
        {"weather": SimpleNamespace(get_model=lambda: model)}, data_dir=tmp_path
    )
    bus = bus_for(tmp_path / "journal.sqlite", sub)
    try:
        bus.publish(replace(event(), side_known=reason != "unknown_side"))
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 0
        assert sub.durable_skips[reason] == 1
        assert not (tmp_path / "calibration/weather.json").exists()
    finally:
        bus.stop()


class LocalLessons:
    def __init__(self, path):
        self.conn = sqlite3.connect(path)
        self.conn.execute("CREATE TABLE IF NOT EXISTS lessons(id INTEGER PRIMARY KEY, detail TEXT)")
        self.fail = True

    def write(self, **kwargs):
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO lessons(detail) VALUES (?)", (json.dumps(kwargs),)
            )
            if self.fail:
                raise OSError("injected transaction rollback")
        return cursor.lastrowid


def test_lessons_write_failure_retries_after_journal_restart(tmp_path):
    store = LocalLessons(tmp_path / "lessons.sqlite")
    path = tmp_path / "journal.sqlite"
    bus = bus_for(path, LessonsWritebackSubscriber(store=store))
    try:
        bus.publish(event())
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 1
        assert store.conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 0
    finally:
        bus.stop()
    store.fail = False
    sub = LessonsWritebackSubscriber(store=store)
    bus = bus_for(path, sub)
    try:
        bus.replay_pending()
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 0
        assert sub.stats["writes"] == 1
        assert store.conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 1
    finally:
        bus.stop()
        store.conn.close()


def test_lessons_unavailable_stays_pending_but_threshold_skip_completes(tmp_path, monkeypatch):
    sub = LessonsWritebackSubscriber()
    monkeypatch.setattr(sub, "_get_store", lambda: None)
    bus = bus_for(tmp_path / "journal.sqlite", sub)
    try:
        bus.publish(event())
        bus.publish(replace(event(), contract_id="small", realized_pnl_cents=500))
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 1
        assert sub.stats["skipped_below_threshold"] == 1
    finally:
        bus.stop()


def test_tracker_durable_receipt_preserves_advisory_alert_after_successful_save(
    tmp_path, monkeypatch
):
    alerts = []
    manager = SimpleNamespace(send_alert=lambda *args, **kwargs: alerts.append(args))
    path = tmp_path / "metrics.json"
    tracker = PerModelTracker(alert_manager=manager, min_predictions_for_alert=1, persist_path=path)
    bus = bus_for(tmp_path / "journal.sqlite", tracker)
    try:
        with monkeypatch.context() as patch:
            fail_replace(patch, path)
            bus.publish(replace(event(), outcome=False))
            bus.replay_pending()
            assert not alerts
        bus.replay_pending()
        assert len(alerts) == 1
        assert bus.stats()["durable_pending"] == 0
    finally:
        bus.stop()
