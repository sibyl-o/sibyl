"""B-7 / D3: launch-time registration, the only absence oracle that survives.

Panel F5 (7/7) rejected polling as the primary mechanism: a transient
`systemd-run` unit without `--remain-after-exit` goes active → *gone*, and blessed
0 and 2 are both `Result=success` first. You would rarely observe the transition,
and if the collector is down across a run's whole life it sees nothing — which is
precisely the window B-7 exists for.

Registration at launch is the last write-point that still exists after systemd has
forgotten the unit.

SOFT AND HARD deadlines, because one number cannot serve this repo: a7-collect's
own envelope is 11–22h (2x variance) while a canary is minutes. A single deadline
either false-pages on a slow-but-fine run or is so loose it never fires.

ATTEMPT SUPERSESSION is load-bearing and was absent from my plan: when attempt N+1
registers, attempt N's pending absence must auto-resolve, or a runner with 3–6
rounds pages on every retry — a self-inflicted storm.
"""

from __future__ import annotations

from sibyl.monitoring.verdict_ledger import Verdict


def _exp(run="rsi_run4_a7", attempt="1", launched=1000.0, soft=3600.0, hard=7200.0):
    from sibyl.monitoring.verdict_expectations import Expectation

    return Expectation(
        run=run,
        attempt=attempt,
        launched_at=launched,
        soft_deadline_s=soft,
        hard_deadline_s=hard,
    )


def _verdict(run="rsi_run4_a7", attempt="1"):
    return Verdict(
        source=f"data/research/{run}/{attempt}/outcome.json",
        run=run,
        attempt=attempt,
        kind="outcome",
        outcome="TERMINAL",
        actionable=True,
        headline="outcome=terminal",
        content_sha256="abc",
        provenance={},
    )


class TestResolution:
    def test_a_matching_verdict_is_present(self) -> None:
        from sibyl.monitoring.verdict_expectations import PRESENT, resolve

        r = resolve(_exp(), verdicts=[_verdict()], expectations=[_exp()], now=99999.0)

        assert r.state == PRESENT
        assert r.actionable is False

    def test_inside_the_soft_deadline_is_running_not_missing(self) -> None:
        """A long run mid-flight must never look like a lost verdict."""
        from sibyl.monitoring.verdict_expectations import STALE_RUNNING, resolve

        r = resolve(_exp(), verdicts=[], expectations=[_exp()], now=1000.0 + 600)

        assert r.state == STALE_RUNNING
        assert r.actionable is False

    def test_past_soft_but_inside_hard_is_overdue_and_does_not_page(self) -> None:
        """Digest-level only. a7's envelope is 11-22h; paging at the low end
        would false-alarm on every slow-but-healthy run."""
        from sibyl.monitoring.verdict_expectations import OVERDUE, resolve

        r = resolve(_exp(), verdicts=[], expectations=[_exp()], now=1000.0 + 5000)

        assert r.state == OVERDUE
        assert r.actionable is False

    def test_past_the_hard_deadline_is_a_lost_verdict_and_pages(self) -> None:
        from sibyl.monitoring.verdict_expectations import NO_ARTIFACT, resolve

        r = resolve(_exp(), verdicts=[], expectations=[_exp()], now=1000.0 + 99999)

        assert r.state == NO_ARTIFACT
        assert r.actionable is True


class TestAttemptSupersession:
    """The storm-preventer. Without it a 3-6 round runner pages on every retry."""

    def test_a_later_attempt_supersedes_an_unresolved_earlier_one(self) -> None:
        from sibyl.monitoring.verdict_expectations import SUPERSEDED, resolve

        first = _exp(attempt="1")
        second = _exp(attempt="2", launched=5000.0)

        r = resolve(first, verdicts=[], expectations=[first, second], now=1000.0 + 99999)

        assert r.state == SUPERSEDED, "attempt 1 is moot once attempt 2 launched"
        assert r.actionable is False

    def test_supersession_beats_the_hard_deadline(self) -> None:
        """Ordering matters: an expired attempt-1 with a live attempt-2 must not
        page, or the retry itself becomes the alarm."""
        from sibyl.monitoring.verdict_expectations import SUPERSEDED, resolve

        first = _exp(attempt="1", hard=1.0)
        second = _exp(attempt="2", launched=5000.0)

        r = resolve(first, verdicts=[], expectations=[first, second], now=1e9)

        assert r.state == SUPERSEDED

    def test_a_different_run_does_not_supersede(self) -> None:
        from sibyl.monitoring.verdict_expectations import NO_ARTIFACT, resolve

        first = _exp(run="rsi_run4_a7", attempt="1")
        other = _exp(run="rsi_run5", attempt="9", launched=5000.0)

        r = resolve(first, verdicts=[], expectations=[first, other], now=1e9)

        assert r.state == NO_ARTIFACT, "supersession is per-run, not global"


class TestOnlyLossPages:
    def test_exactly_one_state_is_actionable(self) -> None:
        """Everything except a genuinely lost verdict is recorded, not paged."""
        from sibyl.monitoring.verdict_expectations import (
            NO_ARTIFACT,
            OVERDUE,
            PRESENT,
            STALE_RUNNING,
            SUPERSEDED,
            is_actionable,
        )

        pages = {
            s
            for s in (PRESENT, STALE_RUNNING, OVERDUE, NO_ARTIFACT, SUPERSEDED)
            if is_actionable(s)
        }

        assert pages == {NO_ARTIFACT}


class TestExpectationStore:
    """Same append-only discipline as the verdict log: one os.write, fsync,
    self-synchronizing records, torn tail tolerated."""

    def test_registered_expectation_reads_back(self, tmp_path) -> None:
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        s.append_expectation(_exp())

        assert s.read_expectations() == [_exp()]

    def test_a_cancelled_expectation_is_removed_from_the_open_set(self, tmp_path) -> None:
        """A registration is written BEFORE the launch, so a launch that fails
        must cancel it — otherwise every failed launch becomes a NO_ARTIFACT page."""
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        s.append_expectation(_exp())
        s.cancel_expectation(_exp())

        assert s.open_expectations() == []
        assert len(s.read_expectations()) == 1, "the record itself is never erased"


class TestCollectorResolvesAbsence:
    def test_an_expired_expectation_pages(self, tmp_path) -> None:
        from sibyl.monitoring.verdict_collector import Collector
        from sibyl.monitoring.verdict_store import VerdictStore

        class T:
            def __init__(self) -> None:
                self.sent: list[str] = []

            def send(self, h: str, b: str) -> bool:
                self.sent.append(h)
                return True

        store = tmp_path / "ledger"
        VerdictStore(store / "verdicts.log", store / "acks.log").append_expectation(
            _exp(launched=0.0, soft=1.0, hard=2.0)
        )
        t = T()
        c = Collector(root=tmp_path, store_dir=store, transport=t)

        c.tick()

        assert any("NO verdict artifact" in h or "wrote NO" in h for h in t.sent), t.sent

    def test_a_running_expectation_does_not_page(self, tmp_path) -> None:
        import time as _time

        from sibyl.monitoring.verdict_collector import Collector
        from sibyl.monitoring.verdict_store import VerdictStore

        class T:
            def __init__(self) -> None:
                self.sent: list[str] = []

            def send(self, h: str, b: str) -> bool:
                self.sent.append(h)
                return True

        store = tmp_path / "ledger"
        VerdictStore(store / "verdicts.log", store / "acks.log").append_expectation(
            _exp(launched=_time.time(), soft=99999.0, hard=999999.0)
        )
        t = T()

        Collector(root=tmp_path, store_dir=store, transport=t).tick()

        assert t.sent == [], "a run in flight is not a lost verdict"
