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
