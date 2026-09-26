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

    def test_feature_subset_lifted_from_spec_into_payload(self):
        """An equities challenger's feature_subset must reach the scorer so it
        scores its own ablated view, not the identical full-feature model
        (flywheel audit #3)."""
        t = _fake_tournament(challengers=["hyp-1-value-tilt"])
        t.state.challengers["hyp-1-value-tilt"] = {
            "active": True,
            "feature_subset": ["pe_ratio", "book_to_market"],
        }
        q = _fake_queue()
        scorer = _scorer_returns(_make_round_result(ic=0.12))
        mod.process_ticket(
            _ticket(ticket_id=8, challenger_name="hyp-1-value-tilt", domain="equities"),
            target_domain="equities",
            tournament=t,
            scorer=scorer,
            queue=q,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert scorer.called
        passed_payload = scorer.call_args[0][0]
        assert passed_payload.get("feature_subset") == ["pe_ratio", "book_to_market"]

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


def _spec(name: str, *, model_id_filter: str | None = None, active: bool = True):
    """Build a real ChallengerSpec (what list_challengers returns)."""
    from sibyl.research.tournament import ChallengerSpec

    return ChallengerSpec(
        name=name,
        parent_model_id="crypto_v16b",
        model_id_filter=model_id_filter,
    )


def _tournament_with_specs(specs):
    """Fake tournament whose list_challengers returns the given specs and
    whose record_round / state.challengers accept those names."""
    t = MagicMock()
    state = MagicMock()
    state.challengers = {s.name: {"active": True} for s in specs}
    t.state = state
    t.recorded = []
    t.list_challengers.return_value = list(specs)
    t.record_round.side_effect = lambda r: t.recorded.append(r)
    t.compute_leaderboard.return_value = []
    t.auto_promote_eligible.return_value = []
    return t


class TestScoreActiveChallengers:
    """The --all-active periodic round: score the whole roster, no queue."""

    def test_scores_every_active_challenger(self):
        specs = [_spec("crypto_tft_v17"), _spec("crypto_mamba_v17")]
        t = _tournament_with_specs(specs)

        def _scorer(payload, as_of):
            from sibyl.research.tournament import RoundResult

            return RoundResult(
                challenger_name=payload["challenger_name"],
                round_at=as_of,
                ic=0.47,
                n_observations=65,
                n_tickers=20,
                pred_std=0.17,
            )

        outcomes = mod.score_active_challengers(
            domain="crypto",
            tournament=t,
            scorer=_scorer,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert len(outcomes) == 2
        assert all(not o.skipped for o in outcomes)
        assert all(o.ticket_id is None for o in outcomes)  # no tickets in this path
        assert {o.challenger_name for o in outcomes} == {"crypto_tft_v17", "crypto_mamba_v17"}
        # A round was recorded for each
        assert len(t.recorded) == 2

    def test_payload_carries_model_id_filter_from_spec(self):
        specs = [_spec("crypto_tft_v17", model_id_filter="crypto_tft_v17")]
        t = _tournament_with_specs(specs)
        seen = {}

        def _scorer(payload, as_of):
            seen.update(payload)
            from sibyl.research.tournament import RoundResult

            return RoundResult(
                challenger_name=payload["challenger_name"],
                round_at=as_of,
                ic=0.5,
                n_observations=10,
                n_tickers=3,
            )

        mod.score_active_challengers(
            domain="crypto",
            tournament=t,
            scorer=_scorer,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        # The spec's model_id_filter + challenger_name + domain reach the scorer
        assert seen["model_id_filter"] == "crypto_tft_v17"
        assert seen["challenger_name"] == "crypto_tft_v17"
        assert seen["domain"] == "crypto"

    def test_dry_run_does_not_score_or_record(self):
        specs = [_spec("a"), _spec("b")]
        t = _tournament_with_specs(specs)
        scorer = MagicMock()
        outcomes = mod.score_active_challengers(
            domain="crypto",
            tournament=t,
            scorer=scorer,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=True,
        )
        assert len(outcomes) == 2
        assert all(not o.skipped and o.ic is None for o in outcomes)
        assert scorer.called is False
        assert t.record_round.called is False

    def test_one_scorer_failure_does_not_sink_the_roster(self):
        specs = [_spec("good1"), _spec("bad"), _spec("good2")]
        t = _tournament_with_specs(specs)

        def _scorer(payload, as_of):
            from sibyl.research.tournament import RoundResult

            if payload["challenger_name"] == "bad":
                raise RuntimeError("model file missing")
            return RoundResult(
                challenger_name=payload["challenger_name"],
                round_at=as_of,
                ic=0.4,
                n_observations=50,
                n_tickers=5,
            )

        outcomes = mod.score_active_challengers(
            domain="crypto",
            tournament=t,
            scorer=_scorer,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        by_name = {o.challenger_name: o for o in outcomes}
        assert by_name["bad"].skipped is True
        assert by_name["bad"].skip_reason.startswith("scorer_failed:")
        # The two good ones still scored + recorded
        assert by_name["good1"].skipped is False
        assert by_name["good2"].skipped is False
        assert len(t.recorded) == 2

    def test_record_failure_isolated_keeps_metric(self):
        specs = [_spec("x")]
        t = _tournament_with_specs(specs)
        t.record_round.side_effect = RuntimeError("disk full")

        def _scorer(payload, as_of):
            from sibyl.research.tournament import RoundResult

            return RoundResult(
                challenger_name="x", round_at=as_of, ic=0.33, n_observations=12, n_tickers=2
            )

        outcomes = mod.score_active_challengers(
            domain="crypto",
            tournament=t,
            scorer=_scorer,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcomes[0].skipped is True
        assert outcomes[0].skip_reason.startswith("record_failed:")
        assert outcomes[0].ic == 0.33  # metric still surfaced

    def test_empty_roster_yields_no_outcomes(self):
        t = _tournament_with_specs([])
        scorer = MagicMock()
        outcomes = mod.score_active_challengers(
            domain="nfl",
            tournament=t,
            scorer=scorer,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
        )
        assert outcomes == []
        # Dormant timer must not call the scorer at all.
        assert scorer.called is False

    def test_window_days_injected_into_payload(self):
        specs = [_spec("crypto_tft_v17", model_id_filter="crypto_tft_v17")]
        t = _tournament_with_specs(specs)
        seen = {}

        def _scorer(payload, as_of):
            seen.update(payload)
            from sibyl.research.tournament import RoundResult

            return RoundResult(
                challenger_name=payload["challenger_name"],
                round_at=as_of,
                ic=0.5,
                n_observations=10,
                n_tickers=3,
            )

        mod.score_active_challengers(
            domain="crypto",
            tournament=t,
            scorer=_scorer,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
            window_days=7,
        )
        # The weekly cadence's 7-day window reaches the scorer.
        assert seen["window_days"] == 7

    def test_window_days_omitted_leaves_payload_unset(self):
        specs = [_spec("crypto_tft_v17")]
        t = _tournament_with_specs(specs)
        seen = {}

        def _scorer(payload, as_of):
            seen.update(payload)
            from sibyl.research.tournament import RoundResult

            return RoundResult(
                challenger_name=payload["challenger_name"],
                round_at=as_of,
                ic=0.5,
                n_observations=10,
                n_tickers=3,
            )

        mod.score_active_challengers(
            domain="crypto",
            tournament=t,
            scorer=_scorer,
            as_of="2026-04-30T00:00:00+00:00",
            dry_run=False,
            window_days=None,
        )
        # No override → scorer falls back to its own default (not our concern here).
        assert "window_days" not in seen


class TestMainOutputFormatting:
    """Lock the per-outcome log line format — no duplicated challenger= label."""

    def test_all_active_ok_line_has_single_challenger_label(self, capsys, monkeypatch, tmp_path):
        import json as _json

        from sibyl.research.tournament import ChallengerSpec, CryptoTournament
        from sibyl.research.tournament_registry import reset_registry, set_scorer, set_tournament

        t = CryptoTournament(state_path=tmp_path / "state.json")
        t.register_challenger(
            ChallengerSpec(name="crypto_tft_v17", model_id_filter="crypto_tft_v17")
        )
        reset_registry()
        set_tournament("crypto", t)

        def _scorer(payload, as_of):
            from sibyl.research.tournament import RoundResult

            return RoundResult(
                challenger_name=payload["challenger_name"],
                round_at=as_of,
                ic=0.61,
                n_observations=40,
                n_tickers=8,
                pred_std=0.2,
            )

        set_scorer("crypto", _scorer)
        # Isolate main()'s ticket-drain from the ambient DB. --all-active drains
        # pending TOURNAMENT_RUN tickets via ResearchQueue(), which hits the
        # ambient pool and trips db.AmbientDbWriteUnderTest — a *BaseException*
        # (by design uncatchable) that main()'s `except Exception` cannot
        # swallow, so it would crash the round. Inject a fake queue with no
        # pending tickets: the drain is a clean no-op and the scoring output
        # under test is unaffected. ResearchQueue is imported inside main(), so
        # patch it on its source module, not on `mod`.
        fake_queue = _fake_queue()
        fake_queue.claim_next.return_value = None
        monkeypatch.setattr("sibyl.research.queue.ResearchQueue", lambda *a, **k: fake_queue)
        monkeypatch.setattr(
            sys, "argv", ["tournament_round.py", "--domain", "crypto", "--all-active"]
        )
        try:
            rc = mod.main()
        finally:
            reset_registry()
        assert rc == 0
        out = capsys.readouterr().out
        ok_lines = [ln for ln in out.splitlines() if ln.startswith("[tour-round] OK")]
        assert ok_lines, out
        # The fix: exactly ONE 'challenger=' per OK line (no duplication).
        for ln in ok_lines:
            assert ln.count("challenger=") == 1, ln
            assert "ticket=" not in ln  # all-active carries no ticket
        json_lines = [ln for ln in out.splitlines() if ln.startswith("{")]
        assert json_lines and _json.loads(json_lines[-1])["mode"] == "all-active"


class TestAllActiveIntegration:
    """End-to-end with REAL objects (no mocks): a real CryptoTournament +
    the real binary scorer adapter + a real validator_outcomes.jsonl, to
    prove asdict(ChallengerSpec) round-trips through the actual scorer and
    a round is recorded with pred_std populated + persisted."""

    def test_real_crypto_tournament_records_round_with_pred_std(self, tmp_path):
        import json
        from datetime import timedelta

        from sibyl.research.tournament import ChallengerSpec, CryptoTournament
        from sibyl.research.tournament_registry import get_scorer

        # Real outcomes file: 40 settled crypto contracts tagged with our model.
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        with outcomes_path.open("w") as fh:
            for i in range(40):
                settled = now - timedelta(days=i % 6)  # inside a 7-day window
                prob = 0.05 + (i % 19) * 0.05  # spread → healthy pred_std
                fh.write(
                    json.dumps(
                        {
                            "domain": "crypto",
                            "model_id": "crypto_tft_v17",
                            "settled_at": settled.isoformat(),
                            "contract_id": f"KX-{i}",
                            "side": "yes",
                            "signal_predicted_prob": prob,
                            # ADR-021 #24: the scorer reads yes_prob fail-closed.
                            "yes_prob": prob,
                            "actual_outcome_yes": prob > 0.5,
                        }
                    )
                    + "\n"
                )

        # Real tournament with one registered challenger.
        t = CryptoTournament(state_path=tmp_path / "state.json")
        t.register_challenger(
            ChallengerSpec(
                name="crypto_tft_v17",
                parent_model_id="crypto_v16b",
                model_id_filter="crypto_tft_v17",
                tags=["dl_expert"],
            )
        )

        # Real scorer adapter, but point it at our temp outcomes via the spec
        # payload. score_active_challengers builds the payload from the spec;
        # outcomes_path is read from payload, so set it on the spec's notes? No —
        # the adapter reads payload["outcomes_path"]; inject via a wrapper.
        real_scorer = get_scorer("crypto")

        def scorer_with_outcomes(payload, as_of):
            payload = {**payload, "outcomes_path": str(outcomes_path)}
            return real_scorer(payload, as_of)

        outcomes = mod.score_active_challengers(
            domain="crypto",
            tournament=t,
            scorer=scorer_with_outcomes,
            as_of=now.isoformat(),
            dry_run=False,
            window_days=7,
        )

        assert len(outcomes) == 1
        assert outcomes[0].skipped is False
        assert outcomes[0].ic is not None
        # The round was persisted with pred_std populated (the #653 field).
        rounds = t.rounds_for("crypto_tft_v17")
        assert len(rounds) == 1
        assert rounds[0].pred_std is not None
        assert rounds[0].pred_std > 0.05  # healthy spread, clears the guard floor
        # And the state file actually persisted it.
        reloaded = CryptoTournament(state_path=tmp_path / "state.json")
        assert len(reloaded.rounds_for("crypto_tft_v17")) == 1


def _load_module(name: str, path: Path):
    s = importlib.util.spec_from_file_location(name, path)
    assert s is not None and s.loader is not None
    m = importlib.util.module_from_spec(s)
    sys.modules[name] = m  # a dataclass resolves its annotations through sys.modules
    s.loader.exec_module(m)
    return m


class TestWeatherAllActiveRound:
    """RSI PR-3a through the path the weekly timer runs (``--domain weather --all-active
    --window-days 7``), with the fake database of tests/unit/research/
    test_weather_venue_fitness.py behind the REAL registry scorer: the deploy re-seed
    lands in the epoch's state file (v3 since RSI PR-3b), the round is scored on events, and
    it persists there."""

    def test_weather_round_scores_events_into_the_v3_state(self, capsys, monkeypatch, tmp_path):
        import sibyl.db as sibyl_db
        from sibyl.research.tournament import WeatherTournament
        from sibyl.research.tournament_registry import reset_registry

        wx = _load_module(
            "_weather_venue_fitness_harness",
            REPO_ROOT / "tests" / "unit" / "research" / "test_weather_venue_fitness.py",
        )
        seed = _load_module(
            "_seed_tournament_challengers", REPO_ROOT / "scripts" / "seed_tournament_challengers.py"
        )
        # Two six-leg events, every cell priced 1/6: 12 cells, 2 observations.
        db = wx._db_of(wx._six_leg_event(22), wx._six_leg_event(21))
        monkeypatch.setattr(sibyl_db.SibylDatabase, "from_env", classmethod(lambda cls: db))
        # The ticket drain reaches for ResearchQueue(); see TestMainOutputFormatting.
        fake_queue = _fake_queue()
        fake_queue.claim_next.return_value = None
        monkeypatch.setattr("sibyl.research.queue.ResearchQueue", lambda *a, **k: fake_queue)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "tournament_round.py",
                "--domain",
                "weather",
                "--all-active",
                "--window-days",
                "7",
                "--as-of",
                wx.AS_OF,
            ],
        )
        reset_registry()
        try:
            seeded = seed.seed_domain("weather")
            rc = mod.main()
        finally:
            reset_registry()
        v3 = "data/research/tournament_state_weather_venue_v3.json"
        assert seeded == f"seeded:weather=weather_v2_baseline@{v3}"
        assert rc == 0
        # 1 - (5 * (1/6)^2 + (5/6)^2) / 6 = 1 - 5/36 = 0.8611 for each event.
        ok = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("[tour-round] OK")]
        assert ok == ["[tour-round] OK challenger=weather_v2_baseline ic=+0.8611 n=2"]
        assert (tmp_path / v3).exists()
        for old in ("v1", "v2"):
            assert not (
                tmp_path / f"data/research/tournament_state_weather_venue_{old}.json"
            ).exists()
        rounds = WeatherTournament().rounds_for("weather_v2_baseline")
        assert [(r.n_observations, r.n_tickers) for r in rounds] == [(2, 12)]
        assert "n_events=2 n_legs=12 " in rounds[0].notes


class TestCompletePendingTickets:
    """The all-active ticket-drain: close TOURNAMENT_RUN tickets the
    materializer enqueued, without re-scoring (the round already scored them)."""

    def test_completes_tickets_for_scored_challengers(self):
        q = _fake_queue()
        q.claim_next.side_effect = [
            _ticket(ticket_id=1, challenger_name="crypto_tft_v17"),
            _ticket(ticket_id=2, challenger_name="crypto_mamba_v17"),
            None,
        ]
        tally = mod.complete_pending_tickets(
            domain="crypto",
            queue=q,
            scored={"crypto_tft_v17", "crypto_mamba_v17"},
            as_of="2026-04-30T00:00:00+00:00",
            max_tickets=10,
        )
        assert tally["completed"] == 2
        assert {tid for tid, _ in q.completed} == {1, 2}
        assert not q.failed

    def test_terminal_fails_ticket_for_inactive_challenger(self):
        q = _fake_queue()
        q.claim_next.side_effect = [
            _ticket(ticket_id=5, challenger_name="deactivated_model"),
            None,
        ]
        tally = mod.complete_pending_tickets(
            domain="crypto",
            queue=q,
            scored={"crypto_tft_v17"},  # the ticket's challenger isn't here
            as_of="2026-04-30T00:00:00+00:00",
            max_tickets=10,
        )
        assert tally["failed_inactive"] == 1
        assert q.failed[0][0] == 5
        assert q.failed[0][2] is False  # terminal, not retry
        assert not q.completed

    def test_wrong_domain_released_at_end_no_reclaim_spin(self):
        # A foreign-domain ticket must be released (retry=True) but only AFTER
        # the claim loop, so it isn't immediately re-claimed (the #663 trap).
        q = _fake_queue()
        q.claim_next.side_effect = [
            _ticket(ticket_id=9, domain="equities", challenger_name="eq_x"),
            _ticket(ticket_id=1, domain="crypto", challenger_name="crypto_tft_v17"),
            None,
        ]
        tally = mod.complete_pending_tickets(
            domain="crypto",
            queue=q,
            scored={"crypto_tft_v17"},
            as_of="2026-04-30T00:00:00+00:00",
            max_tickets=10,
        )
        assert tally["completed"] == 1
        assert tally["released_other_domain"] == 1
        # The crypto ticket completed; the equities ticket released with retry.
        assert q.completed == [(1, q.completed[0][1])]
        assert q.failed[0] == (9, "wrong_domain_drain:crypto", True)

    def test_claim_error_is_best_effort(self):
        q = _fake_queue()
        q.claim_next.side_effect = RuntimeError("PG down")
        tally = mod.complete_pending_tickets(
            domain="crypto",
            queue=q,
            scored={"crypto_tft_v17"},
            as_of="2026-04-30T00:00:00+00:00",
            max_tickets=10,
        )
        assert tally["errors"] == 1  # logged, did not raise

    def test_empty_queue_is_noop(self):
        q = _fake_queue()
        q.claim_next.side_effect = [None]
        tally = mod.complete_pending_tickets(
            domain="crypto",
            queue=q,
            scored=set(),
            as_of="2026-04-30T00:00:00+00:00",
            max_tickets=10,
        )
        assert tally == {
            "completed": 0,
            "failed_inactive": 0,
            "released_other_domain": 0,
            "errors": 0,
        }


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
