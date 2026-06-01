"""Unit tests for scripts/tournament_round.py."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "tournament_round.py"

spec = importlib.util.spec_from_file_location("tournament_round", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["tournament_round"] = mod
spec.loader.exec_module(mod)


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _ticket(
    *,
    ticket_id: int = 1,
    domain: str = "crypto",
    challenger_name: str = "test-challenger",
    extra: dict | None = None,
):
    payload = {
        "domain": domain,
        "challenger_name": challenger_name,
        "rounds": 8,
        **(extra or {}),
    }
    t = MagicMock()
    t.ticket_id = ticket_id
    t.payload = payload
    return t


def _fake_tournament(challengers: list[str] | None = None):
    """In-memory tournament that records record_round calls."""
    t = MagicMock()
    state = MagicMock()
    state.challengers = {name: {"active": True} for name in (challengers or ["test-challenger"])}
    t.state = state
    t.recorded = []  # RoundResult instances passed to record_round

    def _record(result):
        t.recorded.append(result)

    t.record_round.side_effect = _record
    t.compute_leaderboard.return_value = []  # default: no entries
    t.auto_promote_eligible.return_value = []
    return t


def _fake_queue():
    q = MagicMock()
    q.completed = []
    q.failed = []

    def _complete(ticket_id, outcome=None, **kwargs):
        q.completed.append((ticket_id, outcome))

    def _fail(ticket_id, error_message, retry=False):
        q.failed.append((ticket_id, error_message, retry))

    q.complete.side_effect = _complete
    q.fail.side_effect = _fail
    return q


def _make_round_result(ic: float | None = 0.15, n_obs: int = 100):
    from sibyl.research.tournament import RoundResult

    return RoundResult(
        challenger_name="test-challenger",
        round_at=datetime(2026, 4, 30, tzinfo=UTC).isoformat(),
        ic=ic,
        n_observations=n_obs,
        n_tickers=10,
    )


def _scorer_returns(result):
    """Build a fake scorer adapter that returns a fixed RoundResult."""
    return MagicMock(return_value=result)


# ===========================================================================
# process_ticket
# ===========================================================================


class TestProcessTicket:
    def test_happy_path_records_and_completes(self):
        t = _fake_tournament()
        q = _fake_queue()
        result = _make_round_result(ic=0.85)
        scorer = _scorer_returns(result)
        outcome = mod.process_ticket(
            _ticket(ticket_id=42),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcome.skipped is False
        assert outcome.ic == 0.85
        assert outcome.n_observations == 100
        # Round was recorded on the tournament
        assert len(t.recorded) == 1
        assert t.recorded[0].ic == 0.85
        # Ticket was completed with linkage
        assert len(q.completed) == 1
        cid, payload = q.completed[0]
        assert cid == 42
        assert payload["ic"] == 0.85
        assert payload["n_observations"] == 100

    def test_domain_mismatch_skips(self):
        t = _fake_tournament()
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        outcome = mod.process_ticket(
            _ticket(ticket_id=1, domain="equities"),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason and outcome.skip_reason.startswith("domain_mismatch:")
        assert scorer.called is False
        assert q.complete.called is False

    def test_missing_challenger_name_skips(self):
        t = _fake_tournament()
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        outcome = mod.process_ticket(
            _ticket(ticket_id=1, challenger_name=""),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason == "missing_challenger_name"

    def test_unknown_challenger_skips(self):
        t = _fake_tournament(challengers=["other-name"])
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        outcome = mod.process_ticket(
            _ticket(ticket_id=1, challenger_name="ghost"),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason == "unknown_challenger"

    def test_model_id_filter_lifted_from_spec_into_payload(self):
        """Regression: a per-model challenger's model_id_filter must reach the
        scorer, else the v17 DL cohort (crypto_tft_v17 …) scores its round IC
        over EVERY model's outcomes instead of its own."""
        t = _fake_tournament(challengers=["crypto_tft_v17"])
        t.state.challengers["crypto_tft_v17"] = {
            "active": True,
            "model_id_filter": "crypto_tft_v17",
        }
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result(ic=0.12))
        mod.process_ticket(
            _ticket(ticket_id=7, challenger_name="crypto_tft_v17"),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert scorer.called
        passed_payload = scorer.call_args[0][0]
        assert passed_payload.get("model_id_filter") == "crypto_tft_v17"

    def test_ticket_model_id_filter_overrides_spec(self):
        """An explicit ticket model_id_filter wins over the registered spec."""
        t = _fake_tournament(challengers=["crypto_tft_v17"])
        t.state.challengers["crypto_tft_v17"] = {
            "active": True,
            "model_id_filter": "crypto_tft_v17",
        }
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        mod.process_ticket(
            _ticket(
                ticket_id=8,
                challenger_name="crypto_tft_v17",
                extra={"model_id_filter": "explicit_override"},
            ),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        passed_payload = scorer.call_args[0][0]
        assert passed_payload.get("model_id_filter") == "explicit_override"

    def test_no_filter_when_spec_has_none(self):
        """A challenger with no model_id_filter leaves payload unfiltered."""
        t = _fake_tournament(challengers=["plain"])  # {"active": True} only
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        mod.process_ticket(
            _ticket(ticket_id=9, challenger_name="plain"),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        passed_payload = scorer.call_args[0][0]
        assert passed_payload.get("model_id_filter") is None

    def test_dry_run_does_not_call_scorer_or_queue(self):
        t = _fake_tournament()
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        outcome = mod.process_ticket(
            _ticket(),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=True,
        )
        assert outcome.skipped is False
        assert outcome.ic is None
        assert scorer.called is False
        assert t.record_round.called is False
        assert q.complete.called is False

    def test_scorer_failure_skips_with_reason(self):
        t = _fake_tournament()
        q = _fake_queue()
        scorer = MagicMock(side_effect=RuntimeError("model file missing"))
        outcome = mod.process_ticket(
            _ticket(ticket_id=42),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason and outcome.skip_reason.startswith("scorer_failed:")
        assert t.record_round.called is False
        assert q.complete.called is False

    def test_record_failure_skips_but_keeps_metric(self):
        t = _fake_tournament()
        t.record_round.side_effect = RuntimeError("disk full")
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result(ic=0.5))
        outcome = mod.process_ticket(
            _ticket(ticket_id=42),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason and outcome.skip_reason.startswith("record_failed:")
        assert outcome.ic == 0.5  # metric still surfaced

    def test_complete_failure_logs_but_outcome_succeeds(self):
        """If record_round succeeded but complete() failed, outcome is
        still success — the round is persisted."""
        t = _fake_tournament()
        q = _fake_queue()
        q.complete.side_effect = RuntimeError("transient PG")
        scorer = _scorer_returns(_make_round_result(ic=0.5))
        outcome = mod.process_ticket(
            _ticket(ticket_id=42),
            target_domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcome.skipped is False
        assert outcome.ic == 0.5


# ===========================================================================
# run() drains
# ===========================================================================


class TestRun:
    def test_drains_until_empty(self):
        t = _fake_tournament()
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        q.claim_next.side_effect = [
            _ticket(ticket_id=1),
            _ticket(ticket_id=2),
            None,
        ]
        outcomes = mod.run(
            domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            max_tickets=10,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert len(outcomes) == 2
        assert all(not o.skipped for o in outcomes)

    def test_releases_wrong_domain_ticket_immediately(self):
        """A TOURNAMENT_RUN for another domain claimed by mistake gets
        released back to the queue with retry=True so the right
        runner picks it up next."""
        t = _fake_tournament()
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        q.claim_next.side_effect = [
            _ticket(ticket_id=99, domain="equities"),
            None,
        ]
        outcomes = mod.run(
            domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            max_tickets=5,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert len(outcomes) == 1
        assert outcomes[0].skipped is True
        assert outcomes[0].skip_reason and "domain_mismatch" in outcomes[0].skip_reason
        # Released back via fail(retry=True)
        assert len(q.failed) == 1
        assert q.failed[0][0] == 99
        assert q.failed[0][2] is True

    def test_max_tickets_caps_loop(self):
        t = _fake_tournament()
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result())
        q.claim_next.side_effect = [_ticket(ticket_id=i) for i in range(5)] + [None]
        outcomes = mod.run(
            domain="crypto",
            tournament=t,
            scorer=scorer,
            queue=q,
            max_tickets=3,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert len(outcomes) == 3


# ===========================================================================
# maybe_auto_promote
# ===========================================================================


class TestMaybeAutoPromote:
    def test_empty_leaderboard_no_promote(self):
        t = _fake_tournament()
        t.compute_leaderboard.return_value = []
        summary = mod.maybe_auto_promote(t, dry_run=False)
        assert summary["n_entries"] == 0
        assert summary["n_promoted"] == 0

    def test_dry_run_skips_registry_call(self):
        from sibyl.research.tournament import LeaderboardEntry

        t = _fake_tournament()
        entry = LeaderboardEntry(
            challenger_name="leader",
            n_rounds=5,
            mean_ic=0.2,
            std_ic=0.05,
            ic_ir=4.0,
            deflated_sharpe=0.95,
            last_ic=0.21,
            consecutive_lead_rounds=4,
            eligible_for_shadow_soak=True,
            last_updated=datetime.now(UTC).isoformat(),
        )
        t.compute_leaderboard.return_value = [entry]
        summary = mod.maybe_auto_promote(t, dry_run=True)
        assert summary["n_promoted"] == 0
        assert summary["dry_run"] is True
        assert summary["top_entry"] == "leader"
        # auto_promote_eligible should NOT be called in dry-run
        assert t.auto_promote_eligible.called is False
