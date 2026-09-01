"""B-7: the independent liveness checker for the verdict collector.

Panel F5: 'the collector dying silently' is the worst end-state — every verdict
reverts to being dropped and "no new rows" is indistinguishable from "nothing
happened". Something that does NOT share its fate has to notice.

Registered in the audit framework rather than as a new unit: the framework
already has a periodic runner, and warn_delta alerts on NEW signatures without
re-announcing standing ones.
"""

from __future__ import annotations

from pathlib import Path


class TestCollectorLiveness:
    def test_a_fresh_heartbeat_is_ok(self, tmp_path: Path) -> None:
        import time

        from sibyl.auditing.checks.verdict_collector import check_collector_liveness

        hb = tmp_path / ".heartbeat"
        hb.write_text(f"{time.time():.0f}\n")

        f = check_collector_liveness(store_dir=tmp_path)

        assert f.ok is True

    def test_a_stale_heartbeat_is_not_ok(self, tmp_path: Path) -> None:
        import os
        import time

        from sibyl.auditing.checks.verdict_collector import check_collector_liveness

        hb = tmp_path / ".heartbeat"
        hb.write_text("old\n")
        old = time.time() - 7200
        os.utime(hb, (old, old))

        f = check_collector_liveness(store_dir=tmp_path)

        assert f.ok is False
        assert "stale" in f.summary.lower()

    def test_a_missing_heartbeat_is_not_ok(self, tmp_path: Path) -> None:
        """'Never started' is the failure mode, not a clean slate. An absent
        heartbeat must never read as healthy."""
        from sibyl.auditing.checks.verdict_collector import check_collector_liveness

        f = check_collector_liveness(store_dir=tmp_path / "nonexistent")

        assert f.ok is False
        assert f.remediation

    def test_undelivered_verdicts_are_surfaced(self, tmp_path: Path) -> None:
        """A collector that ticks happily while nothing is being delivered is
        the outbox retrying into a void — loud, not silent."""
        import time

        from sibyl.auditing.checks.verdict_collector import check_collector_liveness
        from sibyl.monitoring.verdict_ledger import Verdict
        from sibyl.monitoring.verdict_store import VerdictStore

        (tmp_path / ".heartbeat").write_text(f"{time.time():.0f}\n")
        s = VerdictStore(tmp_path / "verdicts.log", tmp_path / "acks.log")
        s.append_verdict(
            Verdict(
                source="data/research/r/a/outcome.json",
                run="r",
                attempt="a",
                kind="outcome",
                outcome="TERMINAL",
                actionable=True,
                headline="h",
                content_sha256="x",
                provenance={},
            ),
            at=time.time() - 90_000,
        )

        f = check_collector_liveness(store_dir=tmp_path)

        assert f.ok is False
        assert "undelivered" in f.summary.lower() or "pending" in f.summary.lower()

    def test_the_check_is_registered(self) -> None:
        import sibyl.auditing.checks.verdict_collector  # noqa: F401
        from sibyl.auditing.framework import registered_checks

        ids = {(c.surface, c.check_id) for c in registered_checks()}

        assert ("monitoring/verdict-collector", "verdict_collector_liveness") in ids
