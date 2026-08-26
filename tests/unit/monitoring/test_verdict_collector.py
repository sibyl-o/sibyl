"""B-7: the collector tick — scan, ingest, persist, deliver, ack.

Ordering is the correctness argument (see verdict_store): the verdict is durable
BEFORE any send is attempted, and the ack is written only after the transport
confirms. Everything else follows from that.

The transport is injected so the tick is testable without a network, and so a
transport outage is a first-class tested state rather than an incident.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest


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


class TestScanCursor:
    """The cursor must make a rescan cheap WITHOUT ever skipping a changed file.

    `ScanCursor` shipped fully unit-tested but was never wired into the
    collector, so every 5-minute tick re-read every artifact under
    data/research. Wiring it was deliberately deferred while the A7 experiment
    was in flight: a cursor bug's failure mode is SKIPPING a changed artifact —
    i.e. missing the verdict the collector exists to catch — which is a far worse
    outcome than a wasted read. A7 sealed 2026-08-26.

    These tests therefore weight the SAFETY direction: the skip is a performance
    property, but "a changed file is always re-read" is a correctness property.
    """

    @staticmethod
    def _count_reads(monkeypatch) -> list[str]:
        """Record every artifact read so a skip is observable, not inferred."""
        reads: list[str] = []
        original = Path.read_text

        def counting(self, *a, **kw):  # noqa: ANN001, ANN202
            if "data/research" in str(self):
                reads.append(str(self))
            return original(self, *a, **kw)

        monkeypatch.setattr(Path, "read_text", counting)
        return reads

    def test_unchanged_artifact_is_not_reread_on_the_next_tick(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport())
        c.tick()

        reads = self._count_reads(monkeypatch)
        c.tick()

        assert reads == [], f"unchanged artifact was re-read: {reads}"

    def test_a_CHANGED_artifact_is_always_reread(self, tmp_path: Path, monkeypatch) -> None:
        """The null. A coarse (size, mtime) key must not swallow a real change."""
        from sibyl.monitoring.verdict_collector import Collector

        rel = "data/research/rsi_run4/attempt2/outcome.json"
        _artifact(tmp_path, rel, TERMINAL)
        p = tmp_path / rel
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport())
        c.tick()

        mutated = json.loads(TERMINAL)
        mutated["outcome"] = "sealed"
        p.write_text(json.dumps(mutated))
        os.utime(p, (p.stat().st_atime + 10, p.stat().st_mtime + 10))

        reads = self._count_reads(monkeypatch)
        c.tick()

        assert reads, "a CHANGED artifact was skipped — the cursor lost a verdict"
        assert len(c.store.read_verdicts()) == 2, "the revision must reach the ledger"

    def test_cursor_survives_a_fresh_collector(self, tmp_path: Path, monkeypatch) -> None:
        """A restart must not re-read the whole tree — the cursor is durable."""
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport()).tick()

        reads = self._count_reads(monkeypatch)
        Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport()).tick()

        assert reads == [], f"a fresh collector re-read unchanged artifacts: {reads}"

    def test_a_partly_failed_tick_persists_no_cursor_at_all(self, tmp_path: Path) -> None:
        """The cursor is persisted ONLY after a fully successful tick.

        This pins the mechanism, not just the outcome. An earlier version of this
        test asserted only "the verdict survives", and a mutation that recorded
        the cursor BEFORE the append still passed it — because the raise skips
        the end-of-tick persist either way. It was passing for the wrong reason.

        The failure it must catch: persisting per-file. Then a file appended
        before a later failure would be marked seen, and if its append had ALSO
        failed the verdict would be lost with no trace — the silent-loss shape
        B-7 exists to remove.
        """
        from sibyl.monitoring.verdict_collector import Collector

        _artifact(tmp_path, "data/research/rsi_run4/attempt2/outcome.json", TERMINAL)
        _artifact(tmp_path, "data/research/rsi_run4_a7/prelaunch/sweep_artifact.json", SWEEP_OK)
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport())

        real = c.store.append_verdict
        calls = {"n": 0}

        def flaky(v):  # noqa: ANN001, ANN202
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full on the second verdict")
            return real(v)

        c.store.append_verdict = flaky  # type: ignore[method-assign]
        with pytest.raises(OSError):
            c.tick()

        assert calls["n"] == 2, "the first append must have succeeded"
        cursor_file = tmp_path / "ledger" / "scan_cursor.json"
        assert not cursor_file.exists(), (
            "a tick that raised persisted a cursor — a per-file persist would "
            "mark the first artifact seen even though the tick did not complete"
        )

        # And the whole tree is still reachable on the retry.
        c2 = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport())
        c2.tick()
        assert len(c2.store.read_verdicts()) == 2, "a verdict was lost after a failed tick"


class TestSameSizeRewriteIsNeverSkipped:
    """The panel's CRITICAL, reproduced end-to-end.

    7/7 legs found that `(size, mtime)` is not a content identity and that the
    collision is reachable in exactly this workload: a verdict token flipped in
    place is a SAME-SIZE rewrite, and `cp -p` / `rsync -a` / `tar -x` preserve
    mtime. Under the old key the changed verdict skipped forever — the precise
    incident this collector exists to prevent.

    This test performs that attack: same byte length, mtime restored to its old
    value. Only `st_ctime_ns` (kernel-stamped, unsettable from userspace)
    distinguishes them.
    """

    def test_same_size_rewrite_with_restored_mtime_is_still_ingested(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_collector import Collector

        rel = "data/research/rsi_run4/attempt2/outcome.json"
        _artifact(tmp_path, rel, TERMINAL)
        p = tmp_path / rel
        c = Collector(root=tmp_path, store_dir=tmp_path / "ledger", transport=_Transport())
        c.tick()
        assert len(c.store.read_verdicts()) == 1

        before = os.stat(p)
        # Flip the verdict in place at IDENTICAL length, then restore mtime the
        # way cp -p / rsync -a / tar -x would.
        flipped = TERMINAL.replace('"terminal"', '"sealed"  ')
        assert len(flipped) == len(TERMINAL), "the attack requires an equal-length rewrite"
        p.write_text(flipped)
        os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns))

        after = os.stat(p)
        assert after.st_size == before.st_size, "size unchanged"
        assert after.st_mtime_ns == before.st_mtime_ns, "mtime restored"

        c.tick()

        assert len(c.store.read_verdicts()) == 2, (
            "a same-size, mtime-preserved rewrite was SKIPPED — the cursor "
            "silently lost a changed verdict"
        )
