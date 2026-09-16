"""ScoreboardSubscriber must not do its work on the settlement bus (ADR-027 D6 / #53).

The bus dispatches 9 subscribers synchronously. Scoring used to run PG I/O and
computation inline while every other subscriber — and the settle itself — waited,
under a docstring claiming the settle path was never blocked. That claim was true
of the FAILURE path and false of the success one.
"""

from __future__ import annotations

import threading
import time

import pytest

from sibyl.monitoring.scoreboard import ScoreboardConfig, ScoreboardSubscriber


class _Event:
    def __init__(self, contract_id: str = "KXBTC-26JUN0508-B1") -> None:
        self.contract_id = contract_id
        self.domain = "crypto"
        self.settled_at = None
        self.prediction_id = contract_id


@pytest.fixture
def cfg(tmp_path):
    return ScoreboardConfig(data_root=tmp_path)


def test_deferred_on_settlement_does_not_run_work_on_the_caller_thread(cfg):
    """THE point of the change: the bus thread must return without doing the work."""
    worked_on: list[str] = []
    caller = threading.current_thread().name

    sub = ScoreboardSubscriber(db=None, config=cfg, defer=True)
    try:

        def spy(event):
            worked_on.append(threading.current_thread().name)
            time.sleep(0.05)

        sub._score_now = spy  # type: ignore[method-assign]
        sub.on_settlement(_Event())
        # Returned already — the 50ms of "work" has not happened on this thread.
        assert worked_on == [] or worked_on[0] != caller

        assert sub.drain(timeout=5.0), "worker never drained"
        assert worked_on, "worker never ran the work at all"
        assert worked_on[0] != caller, (
            f"work ran on the CALLER thread ({caller}) — still on the settle path"
        )
    finally:
        sub.close(timeout=2.0)


def test_synchronous_mode_is_the_default_so_existing_tests_keep_their_shape(cfg):
    ran_on: list[str] = []
    sub = ScoreboardSubscriber(db=None, config=cfg)
    sub._score_now = lambda e: ran_on.append(threading.current_thread().name)  # type: ignore[method-assign]
    sub.on_settlement(_Event())
    assert ran_on == [threading.current_thread().name]
    assert sub.drain() is True  # no-op in sync mode


def test_a_failing_event_does_not_kill_the_worker(cfg):
    """A dead worker is a silent scoreboard — the failure mode this class exists to avoid."""
    seen: list[str] = []
    sub = ScoreboardSubscriber(db=None, config=cfg, defer=True)
    try:

        def flaky(event):
            seen.append(event.contract_id)
            if event.contract_id == "boom":
                raise RuntimeError("scoring exploded")

        sub._score_now = flaky  # type: ignore[method-assign]
        sub.on_settlement(_Event("boom"))
        sub.on_settlement(_Event("after"))
        assert sub.drain(timeout=5.0)
        assert "after" in seen, "worker died on the first failure and stopped scoring"
    finally:
        sub.close(timeout=2.0)


def test_queue_full_drops_loudly_rather_than_blocking_the_producer(cfg, caplog):
    """Backpressure would reinstate the coupling this change removes — so we drop.

    But a dropped settlement is a LOST MEASUREMENT, which is the one thing this
    subscriber must never do quietly. It has to be counted and logged at error.
    """
    release = threading.Event()
    sub = ScoreboardSubscriber(db=None, config=cfg, defer=True, queue_maxsize=2)
    try:
        sub._score_now = lambda e: release.wait(timeout=5.0)  # type: ignore[method-assign]
        with caplog.at_level("ERROR"):
            for i in range(40):
                sub.on_settlement(_Event(f"c{i}"))
        assert sub.dropped_queue_full > 0, "a size-2 queue swallowed 40 events without dropping"
        assert any(
            "queue FULL" in r.message or "queue FULL" in r.getMessage() for r in caplog.records
        ), "drops were silent — a lost measurement must be loud"
    finally:
        release.set()
        sub.close(timeout=2.0)


def test_close_is_idempotent(cfg):
    sub = ScoreboardSubscriber(db=None, config=cfg, defer=True)
    sub.close(timeout=2.0)
    sub.close(timeout=2.0)  # must not raise


def test_worker_thread_name_matches_a_leak_guarded_prefix(cfg):
    """Rename-drift self-test (#1830 panel round).

    The root conftest's leak guard identifies leaked workers by THREAD-NAME
    prefix (``_LEAK_GUARDED_THREAD_PREFIXES``). A rename at the spawn site
    (``ScoreboardSubscriber.__init__``) fails no behavior test — the guard
    just goes silently blind and leaks accumulate unblamed again. Pin the
    spawn-site name to the guard's own tuple so a rename on either side
    reddens HERE.
    """
    # tests/conftest.py imports as top-level ``conftest`` (tests/ has no
    # __init__.py; pytest's prepend import mode puts tests/ on sys.path).
    from conftest import _LEAK_GUARDED_THREAD_PREFIXES

    sub = ScoreboardSubscriber(db=None, config=cfg, defer=True)
    try:
        assert sub._worker is not None
        assert sub._worker.name.startswith(_LEAK_GUARDED_THREAD_PREFIXES), (
            f"scoreboard worker thread {sub._worker.name!r} matches no guarded "
            f"prefix in {_LEAK_GUARDED_THREAD_PREFIXES!r} — the #1830 leak "
            "guard is blind to it"
        )
    finally:
        sub.close(timeout=2.0)


def test_factory_admits_scoring_before_deferred_work(monkeypatch, tmp_path):
    """Production admission persists work before a scoring callback can run."""
    from datetime import UTC, datetime

    from sibyl.cli.factory import create_settlement_subscribers
    from sibyl.learning.settlement_bus import SettlementEvent

    monkeypatch.setenv("SIBYL_SETTLEMENT_STATE_DIR", str(tmp_path))
    called = []
    monkeypatch.setattr(
        ScoreboardSubscriber, "on_settlement_durable", lambda self, e: called.append(e)
    )
    bus, subscribers = create_settlement_subscribers(["equities"], enable_pg_bus=False)
    event = SettlementEvent("TEST", 0.6, True, 0, "yes", "equities", datetime.now(UTC))
    try:
        receipt = bus.publish(event)
        assert receipt.durable
        assert called == []
        assert bus.stats()["durable_pending"] > 0
        bus.replay_pending()
        assert called == [event]
    finally:
        bus.stop()
        for sub in subscribers:
            if isinstance(sub, ScoreboardSubscriber):
                sub.close()


class TestDropsAreObservable:
    """A counter with no consumer is the defect this whole change exists to avoid.

    Moving failure off the settle path is the point; moving LOSS into a number
    nobody reads would convert a latency problem into a silent correctness one —
    the exact shape of GitHub #1551, a correct detector writing to a journal
    unread for five days.
    """

    def test_worker_health_exposes_depth_drops_and_liveness(self, cfg):
        sub = ScoreboardSubscriber(db=None, config=cfg, defer=True)
        try:
            h = sub.worker_health()
            assert h["scoreboard_defer"] is True
            assert h["scoreboard_worker_alive"] is True
            assert h["scoreboard_dropped_queue_full"] == 0
            assert "scoreboard_queue_depth" in h
        finally:
            sub.close(timeout=2.0)

    def test_worker_alive_goes_false_after_close(self, cfg):
        """A dead worker means the scoreboard silently stopped scoring."""
        sub = ScoreboardSubscriber(db=None, config=cfg, defer=True)
        sub.close(timeout=2.0)
        assert sub.worker_alive is False
        assert sub.worker_health()["scoreboard_worker_alive"] is False

    def test_sync_mode_reports_no_worker_rather_than_claiming_alive(self, cfg):
        sub = ScoreboardSubscriber(db=None, config=cfg)
        h = sub.worker_health()
        assert h["scoreboard_defer"] is False
        assert h["scoreboard_worker_alive"] is None  # not False — there is no worker

    def test_a_drop_escalates_to_the_alert_path_not_just_a_log(self, cfg, monkeypatch):
        """Drops must reach the incident pipeline, rate-limited, never silent."""
        sent: list[tuple[str, str]] = []

        class _Notifier:
            @classmethod
            def from_env(cls):
                return cls()

            def notify_sync(self, event_type, message, details=None, severity="info"):
                sent.append((severity, message))

        import sibyl.monitoring.webhooks as wh

        monkeypatch.setattr(wh, "WebhookNotifier", _Notifier)

        release = threading.Event()
        sub = ScoreboardSubscriber(db=None, config=cfg, defer=True, queue_maxsize=1)
        try:
            sub._score_now = lambda e: release.wait(timeout=5.0)  # type: ignore[method-assign]
            for i in range(15):
                sub.on_settlement(_Event(f"c{i}"))
            assert sub.dropped_queue_full > 0
            assert sent, "drops never reached the alert path — silent measurement loss"
            assert sent[0][0] == "critical"
            # Rate limited: 15 drops must not mean 15 alerts.
            assert len(sent) < sub.dropped_queue_full
        finally:
            release.set()
            sub.close(timeout=2.0)
