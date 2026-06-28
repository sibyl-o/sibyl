"""Unit tests for scripts/alpha_decay_watcher.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "alpha_decay_watcher.py"

spec = importlib.util.spec_from_file_location("alpha_decay_watcher", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["alpha_decay_watcher"] = mod
spec.loader.exec_module(mod)


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _row(
    *,
    domain: str = "crypto",
    settled_at: datetime,
    predicted_prob: float,
    outcome: bool,
) -> dict:
    return {
        "decided_at": settled_at.isoformat(),
        "settled_at": settled_at.isoformat(),
        "contract_id": "TEST-01",
        "domain": domain,
        "decision": "approve",
        "decision_confidence": 0.7,
        "decision_reasoning": "test",
        "suggested_quantity": 5,
        "signal_quantity": 5,
        "signal_predicted_prob": predicted_prob,
        "actual_outcome_yes": outcome,
        "outcome_correct": True,
        "realized_pnl_cents": 100 if outcome else -100,
        "from_cache": False,
    }


def _setup_capture():
    from sibyl.learning.anomaly_to_ticket import (
        reset_subscriber,
        set_subscriber,
    )

    reset_subscriber()
    captured: list[tuple[str, dict]] = []

    class FakeSub:
        def handle(self, event_type, payload):
            captured.append((event_type, dict(payload)))
            return 99

    set_subscriber(FakeSub())  # type: ignore[arg-type]
    return captured, reset_subscriber


# ===========================================================================
# Rank correlation
# ===========================================================================


class TestRankCorrelation:
    def test_perfect_positive_correlation(self):
        ic = mod._rank_correlation([0.1, 0.5, 0.9], [0.0, 1.0, 1.0])
        assert ic is not None
        assert ic > 0.5

    def test_perfect_negative_correlation(self):
        ic = mod._rank_correlation([0.1, 0.5, 0.9], [1.0, 1.0, 0.0])
        assert ic is not None
        assert ic < 0.0

    def test_too_few_observations_returns_none(self):
        assert mod._rank_correlation([0.5], [1.0]) is None
        assert mod._rank_correlation([], []) is None

    def test_zero_variance_returns_none(self):
        # All x identical → no rank variance
        assert mod._rank_correlation([0.5, 0.5, 0.5], [0.0, 1.0, 1.0]) is None


# ===========================================================================
# Bucketing
# ===========================================================================


class TestBucketing:
    def test_recent_vs_baseline_split(self):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        rows = [
            _row(settled_at=now - timedelta(days=5), predicted_prob=0.6, outcome=True),
            _row(settled_at=now - timedelta(days=20), predicted_prob=0.7, outcome=True),
            _row(settled_at=now - timedelta(days=40), predicted_prob=0.4, outcome=False),
            _row(settled_at=now - timedelta(days=80), predicted_prob=0.3, outcome=False),
            # Older than baseline_cutoff → dropped
            _row(settled_at=now - timedelta(days=200), predicted_prob=0.5, outcome=True),
        ]
        buckets = mod.split_by_domain_window(rows, now=now, window_days=30, baseline_days=60)
        assert "crypto" in buckets
        assert len(buckets["crypto"]["recent"]) == 2  # 5d + 20d
        assert len(buckets["crypto"]["baseline"]) == 2  # 40d + 80d

    def test_missing_domain_dropped(self):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        rows = [_row(settled_at=now - timedelta(days=5), predicted_prob=0.6, outcome=True)]
        rows[0]["domain"] = ""  # forge missing domain
        buckets = mod.split_by_domain_window(rows, now=now, window_days=30, baseline_days=60)
        assert buckets == {}


# ===========================================================================
# Domain evaluation
# ===========================================================================


class TestEvaluateDomain:
    def test_decay_detected_when_ic_drops_materially(self):
        # Baseline: well-calibrated. Recent: anti-correlated (IC drops
        # by more than threshold).
        baseline = [
            {"signal_predicted_prob": p, "actual_outcome_yes": p > 0.5}
            for p in [i / 100 for i in range(100)]
        ]
        recent = [
            {"signal_predicted_prob": p, "actual_outcome_yes": p < 0.5}
            for p in [i / 100 for i in range(100)]
        ]
        verdict = mod.evaluate_domain(
            "crypto",
            {"recent": recent, "baseline": baseline},
            min_observations=30,
            ic_delta_threshold=0.05,
        )
        assert verdict["decay_detected"] is True
        assert verdict["ic_delta"] is not None and verdict["ic_delta"] < -0.05

    def test_no_decay_when_ic_stable(self):
        rows = [
            {"signal_predicted_prob": p, "actual_outcome_yes": p > 0.5}
            for p in [i / 100 for i in range(100)]
        ]
        verdict = mod.evaluate_domain(
            "crypto",
            {"recent": rows, "baseline": rows},
            min_observations=30,
            ic_delta_threshold=0.05,
        )
        assert verdict["decay_detected"] is False
        assert abs(verdict["ic_delta"]) < 0.01

    def test_skips_when_too_few_observations(self):
        few = [{"signal_predicted_prob": 0.6, "actual_outcome_yes": True}]
        many = [
            {"signal_predicted_prob": p, "actual_outcome_yes": p > 0.5}
            for p in [i / 100 for i in range(100)]
        ]
        verdict = mod.evaluate_domain(
            "crypto",
            {"recent": few, "baseline": many},
            min_observations=30,
            ic_delta_threshold=0.05,
        )
        assert verdict["skip_reason"] is not None
        assert "recent_n=" in verdict["skip_reason"]
        assert verdict["decay_detected"] is False


# ===========================================================================
# End-to-end main()
# ===========================================================================


class TestEndToEnd:
    def _write_outcomes(self, tmp_path: Path, rows: list[dict]) -> Path:
        path = tmp_path / "validator_outcomes.jsonl"
        with path.open("w") as fh:
            for row in rows:
                fh.write(json.dumps(row, default=str) + "\n")
        return path

    def test_dry_run_does_not_publish(self, tmp_path: Path, monkeypatch, capsys):
        captured, teardown = _setup_capture()
        try:
            # Clock-relative anchor so the fixture's "recent" rows stay
            # inside the watcher's 30-day window regardless of when CI runs.
            # Was hardcoded to 2026-04-30; the watcher uses datetime.now(UTC)
            # internally, so rows drifted out of the recent window over time
            # (28 < 30 min_observations, test silently skipped → 0 publishes).
            now = datetime.now(UTC)
            rows = (
                # baseline period: 40 high-IC rows
                [
                    _row(
                        settled_at=now - timedelta(days=40 + i % 20),
                        predicted_prob=0.1 + (i % 10) * 0.08,
                        outcome=(i % 10) > 4,
                    )
                    for i in range(60)
                ]
                +
                # recent period: 40 anti-correlated rows
                [
                    _row(
                        settled_at=now - timedelta(days=1 + i % 20),
                        predicted_prob=0.1 + (i % 10) * 0.08,
                        outcome=(i % 10) < 5,
                    )
                    for i in range(40)
                ]
            )
            outcomes_path = self._write_outcomes(tmp_path, rows)

            monkeypatch.setattr(
                sys,
                "argv",
                [
                    "alpha_decay_watcher",
                    "--outcomes-path",
                    str(outcomes_path),
                    "--domain",
                    "crypto",
                    "--min-observations",
                    "30",
                    "--dry-run",
                ],
            )
            rc = mod.main()
            assert rc == 0
            # No anomaly publishes in dry-run
            assert all(c[0] != "alpha_decay" for c in captured)
            out = capsys.readouterr().out
            assert "DECAY" in out  # the decay verdict was printed
        finally:
            teardown()

    def test_publishes_when_decay_real(self, tmp_path: Path, monkeypatch):
        captured, teardown = _setup_capture()
        try:
            # Clock-relative anchor so the fixture's "recent" rows stay
            # inside the watcher's 30-day window regardless of when CI runs.
            # Was hardcoded to 2026-04-30; the watcher uses datetime.now(UTC)
            # internally, so rows drifted out of the recent window over time
            # (28 < 30 min_observations, test silently skipped → 0 publishes).
            now = datetime.now(UTC)
            rows = [
                _row(
                    settled_at=now - timedelta(days=40 + i % 20),
                    predicted_prob=0.1 + (i % 10) * 0.08,
                    outcome=(i % 10) > 4,
                )
                for i in range(60)
            ] + [
                _row(
                    settled_at=now - timedelta(days=1 + i % 20),
                    predicted_prob=0.1 + (i % 10) * 0.08,
                    outcome=(i % 10) < 5,
                )
                for i in range(40)
            ]
            outcomes_path = self._write_outcomes(tmp_path, rows)

            monkeypatch.setattr(
                sys,
                "argv",
                [
                    "alpha_decay_watcher",
                    "--outcomes-path",
                    str(outcomes_path),
                    "--domain",
                    "crypto",
                    "--min-observations",
                    "30",
                ],
            )
            rc = mod.main()
            assert rc == 0
            published = [c for c in captured if c[0] == "alpha_decay"]
            assert len(published) == 1
            payload = published[0][1]
            assert payload["domain"] == "crypto"
            assert payload["model"] == "crypto_validator"
            assert payload["ic_delta"] < 0
            assert payload["origin"] == "alpha_decay_watcher"
        finally:
            teardown()

    def test_no_outcomes_returns_zero(self, tmp_path: Path, monkeypatch, capsys):
        empty_path = tmp_path / "empty.jsonl"
        empty_path.write_text("")
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "alpha_decay_watcher",
                "--outcomes-path",
                str(empty_path),
            ],
        )
        rc = mod.main()
        assert rc == 0
        out = capsys.readouterr().out
        assert "nothing to do" in out


# ===========================================================================
# Self-wire of the AnomalyToTicketSubscriber (ADR-021 P0a)
# ===========================================================================


class TestSelfWire:
    """The watcher runs as a standalone oneshot that never goes through the
    LiveTrader factory. Without a self-wire, ``publish_decay`` dead-ends at
    ``get_subscriber() is None`` and the ADR-002 alpha-decay revisit signal
    emits ZERO tickets, silently. ``main()`` must attach a subscriber itself.
    """

    def test_ensure_attaches_when_missing(self, monkeypatch):
        import sibyl.learning.anomaly_to_ticket as att
        import sibyl.research.queue as rq

        att.set_subscriber(None)
        monkeypatch.setattr(rq, "ResearchQueue", lambda *a, **k: object())
        sentinel = object()
        monkeypatch.setattr(att, "AnomalyToTicketSubscriber", lambda *a, **k: sentinel)
        try:
            mod._ensure_anomaly_subscriber()
            assert att.get_subscriber() is sentinel
        finally:
            att.set_subscriber(None)

    def test_ensure_keeps_existing(self):
        """An already-attached subscriber (shared process) is not clobbered."""
        import sibyl.learning.anomaly_to_ticket as att

        existing = object()
        att.set_subscriber(existing)
        try:
            mod._ensure_anomaly_subscriber()
            assert att.get_subscriber() is existing
        finally:
            att.set_subscriber(None)

    def test_main_self_wires_and_produces_ticket(self, tmp_path: Path, monkeypatch):
        """End-to-end through the REAL router/subscriber with NO subscriber
        pre-installed (production reality). ``main()`` must self-wire a real
        ``AnomalyToTicketSubscriber`` and a synthetic alpha_decay anomaly must
        enqueue a ResearchQueue ticket. A fake queue + no-PG dedup store keep
        the path off a live database while exercising route → gate → enqueue.
        """
        import sibyl.learning.anomaly_to_ticket as att
        import sibyl.research.queue as rq

        att.reset_subscriber()

        enqueued: list[tuple[str, dict]] = []

        class _FakeQueue:
            def enqueue(self, kind, payload, caused_by_lesson_id=None):
                enqueued.append((kind, dict(payload)))
                return 4242

        class _NoPgDedup:
            def is_recently_seen(self, *a, **k):
                return None

            def count_in_window(self, *a, **k):
                return None

            def record(self, *a, **k):
                return None

        # Build a REAL subscriber wired to a fake queue + no-PG dedup so the
        # whole router → gate → enqueue path runs without a live database.
        # Constructed BEFORE monkeypatching the class name so the real
        # __init__ is used; the watcher's self-wire then hands back this same
        # instrumented instance.
        real_sub = att.AnomalyToTicketSubscriber(
            queue=_FakeQueue(),
            dedup_store=_NoPgDedup(),
            state_path=str(tmp_path / "anomaly_state.json"),
        )
        monkeypatch.setattr(rq, "ResearchQueue", lambda *a, **k: _FakeQueue())
        monkeypatch.setattr(att, "AnomalyToTicketSubscriber", lambda *a, **k: real_sub)

        now = datetime.now(UTC)
        rows = [
            _row(
                settled_at=now - timedelta(days=40 + i % 20),
                predicted_prob=0.1 + (i % 10) * 0.08,
                outcome=(i % 10) > 4,
            )
            for i in range(60)
        ] + [
            _row(
                settled_at=now - timedelta(days=1 + i % 20),
                predicted_prob=0.1 + (i % 10) * 0.08,
                outcome=(i % 10) < 5,
            )
            for i in range(40)
        ]
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        with outcomes_path.open("w") as fh:
            for row in rows:
                fh.write(json.dumps(row, default=str) + "\n")

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "alpha_decay_watcher",
                "--outcomes-path",
                str(outcomes_path),
                "--domain",
                "crypto",
                "--min-observations",
                "30",
            ],
        )
        try:
            rc = mod.main()
            assert rc == 0
            # (a) main() self-wired a subscriber even though none was pre-set.
            assert att.get_subscriber() is real_sub
            # (b) the synthetic alpha_decay anomaly produced a ResearchQueue ticket.
            assert len(enqueued) == 1
            kind, payload = enqueued[0]
            assert kind == "HYPOTHESIS"
            assert payload["origin"] == "alpha_decay"
            assert payload["domain"] == "crypto"
            assert payload["model"] == "crypto_validator"
            assert payload["ic_delta"] < 0
        finally:
            att.reset_subscriber()
