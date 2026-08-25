"""B-7: the collector tick — scan, ingest, persist, deliver, ack.

Ordering is the correctness argument (see verdict_store): the verdict is durable
BEFORE any send is attempted, and the ack is written only after the transport
confirms. Everything else follows from that.

The transport is injected so the tick is testable without a network, and so a
transport outage is a first-class tested state rather than an incident.
"""

from __future__ import annotations

from pathlib import Path


class _Transport:
    """Records sends; can be told to fail."""

    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[str] = []
        self.fail = fail

    def send(self, headline: str, body: str) -> bool:
        self.sent.append(headline)
        return not self.fail


def _artifact(tmp_path: Path, rel: str, text: str) -> None:
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


TERMINAL = '{"outcome": "terminal", "detail": "seal=abc", "at": "2026-08-21T13:08:55Z"}'
SWEEP_OK = '{"verdict": "satisfiable", "launch_blocked_by": []}'


class TestTick:
    def test_an_actionable_verdict_is_persisted_then_delivered_then_acked(
        self, tmp_path: Path
    ) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        t = _Transport()
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)

        c.tick()

        assert len(t.sent) == 1
        assert c.store.pending() == [], "acked after a successful send"
        assert len(c.store.read_verdicts()) == 1, "and durable regardless"

    def test_a_routine_verdict_is_recorded_but_not_sent(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4_a7/prelaunch/sweep_artifact.json", SWEEP_OK)
        t = _Transport()
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)

        c.tick()

        assert t.sent == [], "a clean gate is logged, not paged"
        assert len(c.store.read_verdicts()) == 1

    def test_a_transport_outage_leaves_the_verdict_pending_not_lost(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        t = _Transport(fail=True)
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)

        c.tick()

        assert len(c.store.read_verdicts()) == 1, "durable before the send was tried"
        assert len(c.store.pending()) == 1, "still owed a delivery"

    def test_a_later_tick_redelivers_after_the_transport_recovers(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        t = _Transport(fail=True)
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)
        c.tick()

        t.fail = False
        c.tick()

        assert c.store.pending() == []

    def test_rescanning_an_unchanged_artifact_does_not_resend(self, tmp_path: Path) -> None:
        """The whole point of the cursor + ack fold: a timer that ticks every
        minute must not page every minute."""
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        t = _Transport()
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)

        c.tick()
        c.tick()
        c.tick()

        assert len(t.sent) == 1

    def test_a_restarted_collector_does_not_resend_history(self, tmp_path: Path) -> None:
        """Restart replay must be silent for already-delivered verdicts."""
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        t1 = _Transport()
        Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t1).tick()

        t2 = _Transport()
        Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t2).tick()

        assert t1.sent and t2.sent == [], "the ack log survives the process"

    def test_a_changed_artifact_is_a_conflict_and_is_delivered(self, tmp_path: Path) -> None:
        """Same lineage, different bytes — a revised verdict under identical
        provenance is research-critical and always notifies."""
        from sibyl.monitoring.verdict_collector import Collector

        rel = "data/research/rsi_run4/attempt2/outcome.json"
        _artifact(tmp_path, rel, TERMINAL)
        t = _Transport()
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)
        c.tick()

        _artifact(tmp_path, rel, TERMINAL.replace("terminal", "sealed"))
        c.tick()

        assert len(t.sent) == 2, "the revision must be delivered too"


class TestSingleWriter:
    """Panel F6, HIGH: 'the one-writer assumption is load-bearing but not
    enforced — overlapping ticks can page forever.'

    A timer whose interval is shorter than a slow tick, or a hand-run collector
    alongside the timer, gives two processes reading the same pending set and
    both sending before either acks.
    """

    def test_a_second_concurrent_tick_is_refused_not_duplicated(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        t = _Transport()
        a = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)
        b = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)

        with a.exclusive():
            assert b.try_lock() is False, "a second collector must not run concurrently"

        assert b.try_lock() is True, "and must succeed once the first releases"

    def test_the_lock_is_released_even_if_the_tick_raises(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport())
        try:
            with c.exclusive():
                raise RuntimeError("boom")
        except RuntimeError:
            pass

        assert c.try_lock() is True, "a crashed tick must not wedge the collector"


class TestTickActuallyTakesTheLock:
    """A lock that exists and is never called is not a control.

    The first version defined `exclusive()` and no caller used it, so two
    concurrent ticks would still both send. Mutate the CONSUMER to prove the
    guard is wired, not merely present.
    """

    def test_a_tick_is_refused_while_another_holds_the_lock(self, tmp_path: Path) -> None:
        import pytest

        from sibyl.monitoring.verdict_collector import Collector, CollectorBusy

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        t = _Transport()
        a = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)
        b = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)

        with a.exclusive():
            with pytest.raises(CollectorBusy):
                b.tick()

        assert t.sent == [], "the locked-out tick must not have delivered anything"

    def test_a_tick_succeeds_once_the_lock_is_free(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        t = _Transport()
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=t)

        assert c.tick() == 1


class TestHeartbeat:
    """Panel F5: the collector dying silently is the worst end-state — every
    verdict reverts to being dropped, and 'no new rows' looks identical to
    'nothing happened'. A liveness signal an INDEPENDENT checker reads is what
    converts that from silent to loud.

    PID-alive is not enough: a collector that runs but has stopped scanning
    looks healthy. The heartbeat is written per completed tick, so it measures
    work, not existence.
    """

    def test_a_tick_stamps_the_heartbeat(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport())
        c.tick()

        assert c.heartbeat_age() is not None
        assert c.heartbeat_age() < 60

    def test_no_heartbeat_reads_as_unknown_not_as_fresh(self, tmp_path: Path) -> None:
        """A collector that has never run must not look healthy — 'never started'
        is the failure mode, not a clean slate."""
        from sibyl.monitoring.verdict_collector import Collector

        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport())

        assert c.heartbeat_age() is None

    def test_a_locked_out_tick_does_not_stamp(self, tmp_path: Path) -> None:
        """Only real work refreshes liveness. If a busy-skip stamped the
        heartbeat, a permanently-wedged lock would read as healthy forever."""
        from sibyl.monitoring.verdict_collector import Collector, CollectorBusy

        store = tmp_path / "ledger"
        a = Collector(root=tmp_path, store_dir=store, transport=_Transport())
        b = Collector(root=tmp_path, store_dir=store, transport=_Transport())

        with a.exclusive():
            try:
                b.tick()
            except CollectorBusy:
                pass

        assert b.heartbeat_age() is None
