"""Unit tests for the kill-switch auto-investigation flywheel.

Covers the subscriber's filter / dedup / packet / LLM-dispatch / patch-
apply / PR-creation paths with all subprocess calls mocked. Daemon
LISTEN/NOTIFY plumbing is exercised at the integration layer (PG
required) — here we test only the synchronous handle() pipeline.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sibyl.learning.kill_switch_investigator import (
    BENIGN_NO_FIX_REASONS,
    CRITICAL_REASONS,
    InvestigationResult,
    KillSwitchInvestigatorSubscriber,
    reset_subscriber,
)


@pytest.fixture(autouse=True)
def _clear_singleton():
    reset_subscriber()
    yield
    reset_subscriber()


@pytest.fixture
def tmp_repo(tmp_path: Path) -> Path:
    """Init a tiny git repo so ``git apply --check`` etc. work."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@sibyl"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    # Seed one file we can patch in tests.
    (repo / "TARGET.md").write_text("alpha\nbeta\ngamma\n")
    subprocess.run(["git", "add", "TARGET.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    # Mirror .claude/rules/risk.md so prompt builder has something to read.
    rules_dir = repo / ".claude" / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "risk.md").write_text("# Risk rules\n- never bypass\n")
    (rules_dir / "kalshi-betting.md").write_text("# Kalshi\n- dedup\n")
    return repo


@pytest.fixture
def artifact_dir(tmp_path: Path) -> Path:
    d = tmp_path / "artifacts"
    d.mkdir()
    return d


def _make_subscriber(
    *,
    repo: Path,
    artifact_dir: Path,
    llm_response: str | None = None,
    llm_provider: str = "claude",
    subprocess_returns: dict[str, subprocess.CompletedProcess[str]] | None = None,
    audit_jsonl: Path | None = None,
    trade_log: Path | None = None,
) -> tuple[KillSwitchInvestigatorSubscriber, MagicMock, MagicMock]:
    """Helper that injects a mock LLM caller + mock subprocess runner."""

    llm_caller = MagicMock(return_value=(llm_response, llm_provider))

    # Default subprocess: real git for the repo, dummy success for gh /
    # journalctl / telegram. Tests that need to override specific cmds
    # pass `subprocess_returns` keyed by argv[0] or a (argv[0], argv[1]) tuple.
    subprocess_returns = subprocess_returns or {}

    def _fake_run(cmd, **kwargs):
        argv = list(cmd) if not isinstance(cmd, str) else cmd.split()
        key0 = argv[0] if argv else ""
        key1 = (argv[0], argv[1]) if len(argv) >= 2 else None
        override = subprocess_returns.get(key1) or subprocess_returns.get(key0)
        if override is not None:
            if kwargs.get("check") and override.returncode != 0:
                raise subprocess.CalledProcessError(
                    override.returncode, cmd, override.stdout, override.stderr
                )
            return override
        # Real `git` for read-only / local ops inside the test repo; `git push`
        # is stubbed because the test repo has no remote.
        if key0 == "git":
            if len(argv) >= 2 and argv[1] == "push":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.run(cmd, **kwargs)
        if key0 == "journalctl":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if key0 == "bash":  # telegram
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if key0 == "gh":
            return subprocess.CompletedProcess(cmd, 0, stdout="https://example/pr/1\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    runner = MagicMock(side_effect=_fake_run)
    sub = KillSwitchInvestigatorSubscriber(
        repo_dir=repo,
        artifact_dir=artifact_dir,
        audit_jsonl_path=audit_jsonl or (repo / "data" / "audit" / "trading_audit.jsonl"),
        trade_log_path=trade_log or (repo / "logs" / "trading" / "trades.jsonl"),
        llm_caller=llm_caller,
        subprocess_runner=runner,
        db=None,  # explicit opt-out → no PG lookup attempted
        telegram_lib_path=str(repo / "nope.sh"),  # missing → telegram is no-op
    )
    return sub, llm_caller, runner


def _trip_payload(
    *,
    reason: str = "reconciliation_escalation",
    domain: str = "crypto",
    trace_id: str = "trace0001",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = {
        "reason": reason,
        "value": 3.0,
        "threshold": 3.0,
        "equity_at_trigger_cents": 100_000,
        "peak_equity_cents": 120_000,
        "positions_open": 2,
        "orders_open": 0,
        "trace_id": trace_id,
    }
    if extra:
        base.update(extra)
    return base


# ── filter ────────────────────────────────────────────────────────────


class TestFilter:
    def test_critical_reason_enters_pipeline(self, tmp_repo, artifact_dir):
        sub, llm, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="root cause: x\n\n_no diff_\n",
        )
        result = sub.handle(
            trip_id=101, payload=_trip_payload(reason="reconciliation_escalation"), domain="crypto"
        )
        # No diff block → investigation_only, but the LLM WAS called and
        # the packet WAS written.
        assert result.status == "investigation_only"
        assert llm.call_count == 1
        assert (artifact_dir / "101.json").is_file()

    @pytest.mark.parametrize("reason", ["manual_halt", "flash_crash_cooldown", "operator_override"])
    def test_non_critical_reason_is_filtered(self, tmp_repo, artifact_dir, reason):
        sub, llm, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)
        result = sub.handle(trip_id=102, payload=_trip_payload(reason=reason), domain="crypto")
        assert result.status == "filtered"
        llm.assert_not_called()
        # No artifact for filtered trips
        assert not (artifact_dir / "102.json").exists()

    def test_critical_reasons_constant_matches_spec(self):
        # Lock the policy: any addition needs a test + audit-log entry.
        assert "reconciliation_escalation" in CRITICAL_REASONS
        assert "daily_loss" in CRITICAL_REASONS
        # Regression guard for the 2026-05-25 producer/consumer drift —
        # the 15:43Z mlb drawdown trip was silently filtered because
        # CRITICAL_REASONS had `drawdown_breach` while the producer in
        # src/sibyl/risk/kill_switch.py emits bare `drawdown`. Mirror
        # every producer reason exactly.
        assert "drawdown" in CRITICAL_REASONS
        assert "drawdown_breach" not in CRITICAL_REASONS  # legacy name; not used
        assert "consecutive_errors" in CRITICAL_REASONS  # plural — matches producer
        assert "velocity_losing_streak" in CRITICAL_REASONS
        assert "velocity_low_sharpe" in CRITICAL_REASONS
        assert "rolling_realized_loss" in CRITICAL_REASONS
        # manual_* trips are NOT critical (operator already knows).
        assert "manual_halt" not in CRITICAL_REASONS

    def test_critical_reasons_match_kill_switch_producer(self):
        """Producer/consumer drift sentinel.

        Walks src/sibyl/risk/kill_switch.py for every literal `reason="…"`
        string and asserts each one is either in CRITICAL_REASONS or
        explicitly in the SKIP_ON_PURPOSE set below. If you add a new
        kill-switch trigger in kill_switch.py, add the reason here OR add
        a one-line comment explaining why it's intentionally skipped.

        Without this guard, every new kill-switch reason silently never
        triggers an investigation — exactly the failure mode that hid 5
        production reasons for weeks.
        """
        import re
        from pathlib import Path

        ks_path = Path(__file__).resolve().parents[3] / "src" / "sibyl" / "risk" / "kill_switch.py"
        text = ks_path.read_text()
        # Find every `reason="…"` literal in kill_switch.py
        producer_reasons = set(re.findall(r"reason=[\'\"]([a-z_]+)[\'\"]", text))
        # Filter out internal / synthetic / manual variants.
        SKIP_ON_PURPOSE = {
            "manual",  # bare default for emergency manual halts
        }
        producer_reasons -= SKIP_ON_PURPOSE
        missing = producer_reasons - CRITICAL_REASONS
        assert not missing, (
            f"kill_switch.py emits these reasons that are NOT in "
            f"CRITICAL_REASONS: {sorted(missing)}. "
            f"Either add them to CRITICAL_REASONS in "
            f"src/sibyl/learning/kill_switch_investigator.py, or add them "
            f"to SKIP_ON_PURPOSE in this test with a comment explaining why."
        )


# ── dedup ─────────────────────────────────────────────────────────────


class TestDedup:
    def test_second_trip_same_domain_reason_is_deduped(self, tmp_repo, artifact_dir):
        sub, llm, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response="no diff\n"
        )
        # First call writes an artifact.
        sub.handle(trip_id=201, payload=_trip_payload(), domain="crypto")
        assert (artifact_dir / "201.json").is_file()
        first_call_count = llm.call_count
        # Second call within 24h → deduped, no LLM call.
        result = sub.handle(trip_id=202, payload=_trip_payload(), domain="crypto")
        assert result.status == "deduped"
        assert llm.call_count == first_call_count
        assert not (artifact_dir / "202.json").exists()

    def test_force_bypasses_dedup(self, tmp_repo, artifact_dir):
        sub, llm, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response="no diff\n"
        )
        sub.handle(trip_id=210, payload=_trip_payload(), domain="crypto")
        n = llm.call_count
        result = sub.handle(trip_id=211, payload=_trip_payload(), domain="crypto", force=True)
        assert result.status == "investigation_only"
        assert llm.call_count == n + 1
        assert (artifact_dir / "211.json").is_file()

    def test_different_domain_not_deduped(self, tmp_repo, artifact_dir):
        sub, llm, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response="no diff\n"
        )
        sub.handle(trip_id=220, payload=_trip_payload(), domain="crypto")
        n = llm.call_count
        result = sub.handle(trip_id=221, payload=_trip_payload(), domain="nhl")
        assert result.status == "investigation_only"
        assert llm.call_count == n + 1

    def test_aged_artifact_does_not_block(self, tmp_repo, artifact_dir, monkeypatch):
        sub, llm, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response="no diff\n"
        )
        sub.handle(trip_id=230, payload=_trip_payload(), domain="crypto")
        # Age the artifact past the 24h window.
        artifact = artifact_dir / "230.json"
        old = (datetime.now(UTC) - timedelta(hours=25)).timestamp()
        import os

        os.utime(artifact, (old, old))
        n = llm.call_count
        result = sub.handle(trip_id=231, payload=_trip_payload(), domain="crypto")
        assert result.status == "investigation_only"
        assert llm.call_count == n + 1


# ── packet shape ──────────────────────────────────────────────────────


class TestPacket:
    def test_packet_contains_trip_and_metadata(self, tmp_repo, artifact_dir):
        sub, _, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response="no diff\n"
        )
        sub.handle(trip_id=301, payload=_trip_payload(), domain="crypto")
        data = json.loads((artifact_dir / "301.json").read_text())
        assert data["trip_id"] == 301
        assert data["domain"] == "crypto"
        assert data["trip_payload"]["reason"] == "reconciliation_escalation"
        assert data["trace_id"] == "trace0001"
        assert "generated_at" in data
        assert "schema_version" in data

    def test_audit_tail_filters_by_event_type_and_window(self, tmp_repo, artifact_dir):
        # Plant an audit jsonl with a mix of in-window + out-of-window rows.
        audit_path = tmp_repo / "audit.jsonl"
        now = datetime.now(UTC)
        rows = [
            # In-window RISK_CHECK
            {
                "event_type": "RISK_CHECK",
                "timestamp": now.isoformat(),
                "data": {"layer": "PositionLimits"},
                "domain": "crypto",
            },
            # In-window ORDER_FILL different domain → filtered out
            {
                "event_type": "ORDER_FILL",
                "timestamp": now.isoformat(),
                "data": {},
                "domain": "nhl",
            },
            # Out-of-window event (way in the past)
            {
                "event_type": "RISK_CHECK",
                "timestamp": (now - timedelta(hours=48)).isoformat(),
                "data": {},
                "domain": "crypto",
            },
            # In-window but wrong event_type
            {
                "event_type": "SETTLEMENT",
                "timestamp": now.isoformat(),
                "data": {},
                "domain": "crypto",
            },
        ]
        audit_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        sub, _, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="no diff\n",
            audit_jsonl=audit_path,
        )
        sub.handle(
            trip_id=310,
            payload=_trip_payload(),
            domain="crypto",
            created_at=now,
        )
        data = json.loads((artifact_dir / "310.json").read_text())
        tail = data["audit_tail"]
        # Only the one RISK_CHECK from crypto inside the window survives.
        assert len(tail) == 1
        assert tail[0]["event_type"] == "RISK_CHECK"
        assert tail[0]["data"]["layer"] == "PositionLimits"

    def test_packet_response_and_prompt_files_written(self, tmp_repo, artifact_dir):
        sub, _, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response="root cause: foo\n"
        )
        sub.handle(trip_id=320, payload=_trip_payload(), domain="crypto")
        assert (artifact_dir / "320.json").is_file()
        assert (artifact_dir / "320.response.md").is_file()
        assert (artifact_dir / "320.prompt.md").is_file()
        body = (artifact_dir / "320.response.md").read_text()
        assert "root cause: foo" in body


# ── LLM dispatch / patch extraction ───────────────────────────────────


class TestDispatch:
    def test_llm_unavailable_returns_status(self, tmp_repo, artifact_dir):
        sub, llm, runner = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response=None, llm_provider="none"
        )
        result = sub.handle(trip_id=401, payload=_trip_payload(), domain="crypto")
        assert result.status == "llm_unavailable"
        # PR creation never invoked.
        gh_calls = [c for c in runner.call_args_list if c.args[0][0:2] == ["gh", "pr"]]
        assert gh_calls == []

    def test_no_diff_block_yields_investigation_only(self, tmp_repo, artifact_dir):
        sub, _, runner = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="Root cause: the trader was confused.\n",
        )
        result = sub.handle(trip_id=410, payload=_trip_payload(), domain="crypto")
        assert result.status == "investigation_only"
        assert result.note == "no_diff_block"
        gh_pr_create = [c for c in runner.call_args_list if c.args[0][:3] == ["gh", "pr", "create"]]
        assert gh_pr_create == []

    def test_diff_that_fails_apply_yields_investigation_only(self, tmp_repo, artifact_dir):
        # A diff that references a path that doesn't exist in the repo.
        bad = (
            "```diff\n"
            "--- a/DOES_NOT_EXIST.md\n"
            "+++ b/DOES_NOT_EXIST.md\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
            "```\n"
        )
        sub, _, runner = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response=bad
        )
        result = sub.handle(trip_id=420, payload=_trip_payload(), domain="crypto")
        assert result.status == "investigation_only"
        assert result.note == "patch_apply_check_failed"
        gh_pr_create = [c for c in runner.call_args_list if c.args[0][:3] == ["gh", "pr", "create"]]
        assert gh_pr_create == []

    def test_clean_diff_opens_draft_pr(self, tmp_repo, artifact_dir):
        # Build a real, applies-cleanly diff against TARGET.md:
        # modify, capture diff, restore working copy.
        target = tmp_repo / "TARGET.md"
        original = target.read_text()
        target.write_text("alpha\nBETA\ngamma\n")
        diff = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=tmp_repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        target.write_text(original)
        assert "diff --git" in diff

        response = f"Root cause: BETA matters.\n\n```diff\n{diff}```\n\nTest plan: vibes\n"
        sub, _, runner = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response=response
        )
        result = sub.handle(trip_id=430, payload=_trip_payload(), domain="crypto")
        assert result.status == "pr_opened"
        assert result.pr_url == "https://example/pr/1"
        gh_pr_create = [c for c in runner.call_args_list if c.args[0][:3] == ["gh", "pr", "create"]]
        assert len(gh_pr_create) == 1
        argv = gh_pr_create[0].args[0]
        assert "--draft" in argv
        assert any("auto-investigate killswitch" in a for a in argv)
        # And the commit landed (then we restored HEAD).
        # The remote-push call should have happened.
        push_calls = [c for c in runner.call_args_list if c.args[0][:2] == ["git", "push"]]
        assert push_calls, "expected a git push call"

    def test_ci_retry_exhausted_escalates_to_ops_ticket(self, tmp_repo, artifact_dir):
        target = tmp_repo / "TARGET.md"
        original = target.read_text()
        target.write_text("alpha\nBETA\ngamma\n")
        diff = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=tmp_repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        target.write_text(original)
        response = f"Root cause: BETA matters.\n\n```diff\n{diff}```\n\nTest plan: vibes\n"
        sub, _, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response=response
        )
        sub._maybe_rerun_ci = MagicMock(return_value=False)
        sub._enqueue_ci_failure_ticket = MagicMock()

        result = sub.handle(trip_id=431, payload=_trip_payload(), domain="crypto")

        assert result.status == "investigation_only"
        assert result.note == "ci_retry_exhausted"
        assert result.pr_url == "https://example/pr/1"
        sub._enqueue_ci_failure_ticket.assert_called_once()

    def test_push_retry_patch_isolates_git_from_main_checkout(self, tmp_repo, artifact_dir):
        """Regression for the pre-merge panel's CRITICAL finding: the retry-patch
        apply+commit+push runs in an ISOLATED worktree, leaving the daemon's own
        checkout exactly as it was — same branch, same HEAD, clean tree, no
        detached HEAD, no leftover worktree. (Push itself fails — no remote —
        which is fine; isolation is the property under test.)"""

        def _g(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=tmp_repo, capture_output=True, text=True, check=True
            ).stdout.strip()

        # Build a valid patch from a real edit, then restore the working tree.
        target = tmp_repo / "TARGET.md"
        original = target.read_text()
        target.write_text("alpha\nBETA\ngamma\n")
        patch = subprocess.run(
            ["git", "diff", "HEAD"], cwd=tmp_repo, capture_output=True, text=True, check=True
        ).stdout
        target.write_text(original)
        subprocess.run(["git", "branch", "pr-fix"], cwd=tmp_repo, check=True)

        before_branch = _g("rev-parse", "--abbrev-ref", "HEAD")
        before_head = _g("rev-parse", "HEAD")
        before_status = _g("status", "--porcelain")  # fixture leaves .claude/ untracked
        before_prfix = _g("rev-parse", "pr-fix")

        sub, _, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)
        sub._subprocess_runner = subprocess.run  # REAL git, not the injected mock

        ok = sub._push_retry_patch(branch="pr-fix", patch=patch, commit_message="ci retry test\n")

        assert ok is False  # no 'origin' remote -> push fails, but cleanly
        # The daemon's own checkout is pristine — the whole point of the redesign.
        assert _g("rev-parse", "--abbrev-ref", "HEAD") == before_branch == "main"
        assert _g("rev-parse", "HEAD") == before_head
        assert _g("status", "--porcelain") == before_status  # tree unchanged by us
        assert _g("worktree", "list").count("\n") == 0  # only main remains
        # On push FAILURE the PR branch ref is rolled back — never left committed-
        # but-unpushed (else a re-apply of the same patch would stall the retry).
        assert _g("rev-parse", "pr-fix") == before_prfix
        shown = subprocess.run(
            ["git", "show", "pr-fix:TARGET.md"], cwd=tmp_repo, capture_output=True, text=True
        ).stdout
        assert "BETA" not in shown  # commit rolled back on push failure

    def test_push_retry_patch_lands_on_branch_when_push_succeeds(self, tmp_repo, artifact_dir):
        """Happy path: the fixture's default runner stubs `git push` success while
        running real git for everything else, so the patch is applied + committed on
        the PR branch in the isolated worktree, the call returns True, and the
        daemon's own checkout stays pristine."""

        def _g(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=tmp_repo, capture_output=True, text=True, check=True
            ).stdout.strip()

        target = tmp_repo / "TARGET.md"
        original = target.read_text()
        target.write_text("alpha\nBETA\ngamma\n")
        patch = subprocess.run(
            ["git", "diff", "HEAD"], cwd=tmp_repo, capture_output=True, text=True, check=True
        ).stdout
        target.write_text(original)
        subprocess.run(["git", "branch", "pr-fix"], cwd=tmp_repo, check=True)

        before_branch = _g("rev-parse", "--abbrev-ref", "HEAD")
        before_head = _g("rev-parse", "HEAD")

        # Default runner: real git for local ops, `git push` stubbed to success.
        sub, _, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)

        ok = sub._push_retry_patch(branch="pr-fix", patch=patch, commit_message="ci retry ok\n")

        assert ok is True  # push "succeeded" -> commit kept, not rolled back
        assert _g("rev-parse", "--abbrev-ref", "HEAD") == before_branch == "main"
        assert _g("rev-parse", "HEAD") == before_head  # daemon checkout untouched
        assert _g("worktree", "list").count("\n") == 0  # worktree torn down
        shown = subprocess.run(
            ["git", "show", "pr-fix:TARGET.md"], cwd=tmp_repo, capture_output=True, text=True
        ).stdout
        assert "BETA" in shown  # patch landed + committed on the PR branch

    def test_handle_returns_result_dataclass(self, tmp_repo, artifact_dir):
        sub, _, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response="no diff\n"
        )
        result = sub.handle(trip_id=440, payload=_trip_payload(), domain="crypto")
        assert isinstance(result, InvestigationResult)
        as_dict = result.to_dict()
        assert as_dict["status"] == "investigation_only"
        assert as_dict["trip_id"] == 440


# ── benign no-fix gap-ticket suppression (OPS_TICKET #1388, trip 440) ──────
#
# reconciliation_escalation is a known benign / operator-gated false-positive:
# the no-diff investigation outcome is EXPECTED (source suppression needs
# operator sign-off, not an auto-PR), so it must NOT raise a recurring
# kill_switch_no_playbook gap OPS_TICKET. The trip is still investigated; only
# the redundant research-queue ticket is skipped.
class TestBenignNoFixGapSuppression:
    def test_benign_constant_is_subset_of_critical(self):
        # Benign reasons must still be *investigated* (i.e. pass the
        # CRITICAL_REASONS filter) — otherwise the skip never triggers.
        assert BENIGN_NO_FIX_REASONS
        assert BENIGN_NO_FIX_REASONS <= CRITICAL_REASONS
        assert "reconciliation_escalation" in BENIGN_NO_FIX_REASONS

    def test_benign_reason_no_diff_skips_gap_ticket(self, tmp_repo, artifact_dir):
        sub, llm, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            # No fenced diff → investigation_only (no fix produced).
            llm_response="Root cause: value==threshold==3 boundary identity.\n",
        )
        # Deterministic: no PG, force the no-playbook branch + observe enqueue.
        sub._lookup_playbooks = MagicMock(return_value=[])
        sub._enqueue_gap_ticket = MagicMock()
        result = sub.handle(
            trip_id=440,
            payload=_trip_payload(reason="reconciliation_escalation"),
            domain="crypto",
        )
        # Still fully investigated — status/note unchanged (no regression).
        assert result.status == "investigation_only"
        assert result.note == "no_diff_block"
        assert llm.call_count == 1
        # The gap OPS_TICKET is suppressed and the skip is observable.
        sub._enqueue_gap_ticket.assert_not_called()
        assert sub.benign_no_fix_count == 1

    def test_non_benign_reason_no_diff_still_enqueues_gap_ticket(self, tmp_repo, artifact_dir):
        # A genuine research gap (rolling_realized_loss — a non-benign CRITICAL
        # reason with no curated baseline, no playbook, no fix) must STILL enqueue;
        # the benign skip is narrow, not a blanket disable.
        sub, _, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="Root cause: real unexplained loss.\n",
        )
        sub._lookup_playbooks = MagicMock(return_value=[])
        sub._enqueue_gap_ticket = MagicMock()
        result = sub.handle(
            trip_id=441,
            payload=_trip_payload(reason="rolling_realized_loss"),
            domain="crypto",
        )
        assert result.status == "investigation_only"
        sub._enqueue_gap_ticket.assert_called_once()
        assert sub.benign_no_fix_count == 0

    def test_mlb_daily_loss_no_diff_suppressed_by_curated_playbook(self, tmp_repo, artifact_dir):
        # OPS #2007: an mlb daily_loss trip the LLM can't auto-fix must NOT mint a
        # kill_switch_no_playbook gap ticket — the curated baseline makes
        # `playbooks` non-empty, hitting KSI's suppression branch. PG is forced
        # dry so the *real* curated fallback (not a mock) is the path exercised.
        sub, _, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="Root cause: correct halt of a losing book; no code fix.\n",
        )
        sub._enqueue_gap_ticket = MagicMock()
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            result = sub.handle(
                trip_id=1122,
                payload=_trip_payload(reason="daily_loss", domain="mlb"),
                domain="mlb",
            )
        assert result.status == "investigation_only"
        assert result.note == "no_diff_block"
        # Curated baseline found → gap ticket suppressed, and it is NOT counted as
        # a benign-reason skip (daily_loss ∉ BENIGN_NO_FIX_REASONS).
        sub._enqueue_gap_ticket.assert_not_called()
        assert sub.benign_no_fix_count == 0

    def test_crypto_daily_loss_no_diff_suppressed_by_curated_playbook(self, tmp_repo, artifact_dir):
        # OPS #2029: a crypto daily_loss trip the LLM can't auto-fix must NOT mint a
        # kill_switch_no_playbook gap ticket — the curated baseline makes
        # `playbooks` non-empty, hitting KSI's suppression branch. PG is forced
        # dry so the *real* curated fallback (not a mock) is the path exercised.
        sub, _, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="Root cause: correct halt of a losing book; no code fix.\n",
        )
        sub._enqueue_gap_ticket = MagicMock()
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            result = sub.handle(
                trip_id=1151,
                payload=_trip_payload(reason="daily_loss", domain="crypto"),
                domain="crypto",
            )
        assert result.status == "investigation_only"
        assert result.note == "no_diff_block"
        # Curated baseline found → gap ticket suppressed, and it is NOT counted as
        # a benign-reason skip (daily_loss ∉ BENIGN_NO_FIX_REASONS).
        sub._enqueue_gap_ticket.assert_not_called()
        assert sub.benign_no_fix_count == 0

    def test_mlb_drawdown_no_diff_suppressed_by_curated_playbook(self, tmp_repo, artifact_dir):
        # OPS #2215: an mlb drawdown trip the LLM can't auto-fix must NOT mint a
        # kill_switch_no_playbook gap ticket — the curated baseline makes
        # `playbooks` non-empty, hitting KSI's suppression branch. PG is forced
        # dry so the *real* curated fallback (not a mock) is the path exercised.
        sub, _, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="Root cause: correct halt of a losing book; no code fix.\n",
        )
        sub._enqueue_gap_ticket = MagicMock()
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            result = sub.handle(
                trip_id=1360,
                payload=_trip_payload(reason="drawdown", domain="mlb"),
                domain="mlb",
            )
        assert result.status == "investigation_only"
        assert result.note == "no_diff_block"
        # Curated baseline found → gap ticket suppressed, and it is NOT counted as
        # a benign-reason skip (drawdown ∉ BENIGN_NO_FIX_REASONS).
        sub._enqueue_gap_ticket.assert_not_called()
        assert sub.benign_no_fix_count == 0

    def test_weather_drawdown_no_diff_suppressed_by_curated_playbook(self, tmp_repo, artifact_dir):
        # OPS #2271: a weather drawdown trip the LLM can't auto-fix must NOT mint a
        # kill_switch_no_playbook gap ticket — the curated baseline makes
        # `playbooks` non-empty, hitting KSI's suppression branch. PG is forced
        # dry so the *real* curated fallback (not a mock) is the path exercised.
        sub, _, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="Root cause: correct halt of a losing book; no code fix.\n",
        )
        sub._enqueue_gap_ticket = MagicMock()
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            result = sub.handle(
                trip_id=1466,
                payload=_trip_payload(reason="drawdown", domain="weather"),
                domain="weather",
            )
        assert result.status == "investigation_only"
        assert result.note == "no_diff_block"
        # Curated baseline found → gap ticket suppressed, and it is NOT counted as
        # a benign-reason skip (drawdown ∉ BENIGN_NO_FIX_REASONS).
        sub._enqueue_gap_ticket.assert_not_called()
        assert sub.benign_no_fix_count == 0

    def test_weather_daily_loss_no_diff_suppressed_by_curated_playbook(
        self, tmp_repo, artifact_dir
    ):
        # OPS #2354: a weather daily_loss trip the LLM can't auto-fix must NOT mint a
        # kill_switch_no_playbook gap ticket — the curated baseline makes
        # `playbooks` non-empty, hitting KSI's suppression branch. PG is forced
        # dry so the *real* curated fallback (not a mock) is the path exercised.
        sub, _, _ = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="Root cause: correct halt of a losing book; no code fix.\n",
        )
        sub._enqueue_gap_ticket = MagicMock()
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            result = sub.handle(
                trip_id=1592,
                payload=_trip_payload(reason="daily_loss", domain="weather"),
                domain="weather",
            )
        assert result.status == "investigation_only"
        assert result.note == "no_diff_block"
        # Curated baseline found → gap ticket suppressed, and it is NOT counted as
        # a benign-reason skip (daily_loss ∉ BENIGN_NO_FIX_REASONS).
        sub._enqueue_gap_ticket.assert_not_called()
        assert sub.benign_no_fix_count == 0

    def test_benign_reason_with_clean_diff_still_opens_pr(self, tmp_repo, artifact_dir):
        # The skip is scoped to the no-diff path: if the LLM *does* produce a
        # valid fix for a benign-class trip, the PR path is unaffected.
        target = tmp_repo / "TARGET.md"
        original = target.read_text()
        target.write_text("alpha\nBETA\ngamma\n")
        diff = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=tmp_repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        target.write_text(original)
        response = f"Root cause: BETA.\n\n```diff\n{diff}```\n\nTest plan: vibes\n"
        sub, _, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response=response
        )
        sub._lookup_playbooks = MagicMock(return_value=[])
        sub._enqueue_gap_ticket = MagicMock()
        result = sub.handle(
            trip_id=442,
            payload=_trip_payload(reason="reconciliation_escalation"),
            domain="crypto",
        )
        assert result.status == "pr_opened"
        sub._enqueue_gap_ticket.assert_not_called()
        assert sub.benign_no_fix_count == 0


class TestGapTicketTripIdDedup:
    """``_enqueue_gap_ticket`` is idempotent per ``trip_id``.

    Regression guard for the 2026-06-11 07:00 burst: ~136
    ``reconciliation_escalation`` phantom OPS_TICKETs = 18 distinct trip_ids ×
    ~8 duplicate tickets each. Belt-and-suspenders to the BENIGN_NO_FIX skip:
    even a *non-benign* trip must only ever produce ONE
    ``origin=kill_switch_no_playbook`` gap ticket per ``trip_id``, and a
    replay/backfill must not re-enqueue.
    """

    @staticmethod
    def _stub_queue(monkeypatch):
        """A fake ResearchQueue whose enqueue feeds back into list_tickets.

        Mirrors the recording pattern in ``test_gap_ticket_isolation.py`` but
        backs the writes with an in-memory store that ``list_tickets`` /
        ``recent_outcomes`` read from — so the second ``_enqueue_gap_ticket``
        call for the same ``trip_id`` sees the first call's ticket and dedups.
        Returns the list of enqueued ``(kind, payload)`` tuples.
        """
        import sibyl.research.queue as rq_mod

        store: list[Any] = []
        writes: list[tuple[str, dict]] = []

        def _enqueue(self, kind, payload, **kw):  # noqa: ANN001
            writes.append((kind, payload))
            tid = len(store) + 1
            store.append(
                rq_mod.Ticket(
                    ticket_id=tid,
                    kind=kind,
                    payload=dict(payload),
                    status="queued",
                    priority=kw.get("priority", 5),
                    retry_count=0,
                    created_at=datetime.now(UTC),
                )
            )
            return tid

        def _list_tickets(self, *, status=None, kind=None, limit=50):  # noqa: ANN001
            return [
                t
                for t in store
                if (status is None or t.status == status) and (kind is None or t.kind == kind)
            ][:limit]

        def _recent_outcomes(self, kind=None, *, hours=24):  # noqa: ANN001
            return []

        monkeypatch.setattr(rq_mod.ResearchQueue, "__init__", lambda self: None)
        monkeypatch.setattr(rq_mod.ResearchQueue, "enqueue", _enqueue)
        monkeypatch.setattr(rq_mod.ResearchQueue, "list_tickets", _list_tickets)
        monkeypatch.setattr(rq_mod.ResearchQueue, "recent_outcomes", _recent_outcomes)
        return writes

    def test_same_trip_id_enqueues_only_once(self, tmp_repo, artifact_dir, monkeypatch):
        writes = self._stub_queue(monkeypatch)
        sub, _, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)

        sub._enqueue_gap_ticket(trip_id=900, reason="daily_loss", domain="crypto")
        sub._enqueue_gap_ticket(trip_id=900, reason="daily_loss", domain="crypto")

        assert len(writes) == 1, f"duplicate gap ticket for same trip_id: {writes}"
        assert writes[0][1]["trip_id"] == 900
        assert sub.gap_ticket_deduped_count == 1

    def test_different_trip_ids_each_enqueue_once(self, tmp_repo, artifact_dir, monkeypatch):
        writes = self._stub_queue(monkeypatch)
        sub, _, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)

        sub._enqueue_gap_ticket(trip_id=910, reason="daily_loss", domain="crypto")
        sub._enqueue_gap_ticket(trip_id=911, reason="daily_loss", domain="crypto")

        assert {w[1]["trip_id"] for w in writes} == {910, 911}
        assert len(writes) == 2
        assert sub.gap_ticket_deduped_count == 0

    def test_burst_same_trip_id_enqueues_only_once(self, tmp_repo, artifact_dir, monkeypatch):
        # The actual incident shape: ~8 fan-out calls for one trip_id.
        writes = self._stub_queue(monkeypatch)
        sub, _, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)

        for _ in range(8):
            sub._enqueue_gap_ticket(trip_id=920, reason="reconciliation_escalation", domain="nhl")

        assert len(writes) == 1, f"burst must collapse to one ticket: {writes}"
        assert sub.gap_ticket_deduped_count == 7


# ────────────────────── _handle_notify observability ──────────────────────
#
# Regression guard for the 2026-05-25 silent-no-op investigation: the daemon
# was alive for 20h, LISTENing correctly, and produced ZERO journal entries
# despite 5 critical trips landing in sibyl_events. Root-cause work concluded
# the silent return paths in `_handle_notify` (event_type filter, missing-id,
# row-not-found, payload-not-dict) had no log lines, making it impossible to
# tell from the journal whether NOTIFY was even being delivered.
#
# These tests pin the contract: EVERY branch of `_handle_notify` MUST emit at
# least one log record. The journal is the operator's only forensic surface
# for this daemon — silent drops are a defect, not an optimization.


class TestHandleNotifyObservability:
    def _daemon(self) -> Any:
        """Build a daemon with no subscriber wiring — we only exercise the
        `_handle_notify` payload-parsing branches, which return BEFORE the
        worker-thread dispatch.
        """
        from sibyl.learning.kill_switch_investigator import KillSwitchInvestigatorDaemon

        d = KillSwitchInvestigatorDaemon()
        # `_handle_notify` may consult `_reader_conn` on the happy path.
        # All branches we test here return before that — so leave it None.
        return d

    def test_every_notify_logs_receipt(self, caplog):
        """The top of `_handle_notify` MUST emit an INFO line carrying the
        raw payload — otherwise the operator has no way to tell whether
        NOTIFY is being delivered at all.
        """
        d = self._daemon()
        with caplog.at_level("INFO", logger="sibyl.learning.kill_switch_investigator"):
            d._handle_notify('{"id": 1, "event_type": "trip", "domain": "crypto"}')
        assert any("NOTIFY received" in r.message for r in caplog.records), (
            "every NOTIFY must produce a receipt log; "
            f"got records: {[r.message for r in caplog.records]}"
        )

    def test_malformed_payload_logs_warning(self, caplog):
        d = self._daemon()
        with caplog.at_level("WARNING", logger="sibyl.learning.kill_switch_investigator"):
            d._handle_notify("{not json")
        assert any("malformed NOTIFY payload" in r.message for r in caplog.records)

    def test_non_trip_event_logs_skip(self, caplog):
        d = self._daemon()
        with caplog.at_level("INFO", logger="sibyl.learning.kill_switch_investigator"):
            d._handle_notify('{"id": 1, "event_type": "settled", "domain": "crypto"}')
        assert any("skipped non-trip" in r.message for r in caplog.records)

    def test_missing_id_logs_warning(self, caplog):
        d = self._daemon()
        with caplog.at_level("WARNING", logger="sibyl.learning.kill_switch_investigator"):
            d._handle_notify('{"event_type": "trip", "domain": "crypto"}')
        assert any("missing/invalid id" in r.message for r in caplog.records)

    def test_id_not_int_logs_warning(self, caplog):
        d = self._daemon()
        with caplog.at_level("WARNING", logger="sibyl.learning.kill_switch_investigator"):
            d._handle_notify('{"id": "not-an-int", "event_type": "trip", "domain": "crypto"}')
        assert any("missing/invalid id" in r.message for r in caplog.records)


# ────────────────────── ChatActions tap-to-act ──────────────────────
#
# Operator-in-the-loop wiring (2026-05-25): every terminal status of
# handle() should also enqueue an ALERT-kind chat_action via
# ChatActions.request_alert(). The openclaw-poller (when enabled)
# delivers it as a Telegram message with inline buttons; if the poller
# is off, the row is still persisted so the chatops portal can render.
#
# Critical contract: ChatActions failures MUST NOT break the investigator.


class TestChatActionsEnqueue:
    def _build(self, tmp_repo, artifact_dir, *, llm_response: str | None):
        """Helper: build subscriber with a MagicMock chat_actions."""
        sub, llm, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response=llm_response
        )
        chat = MagicMock()
        chat.request_alert = MagicMock(return_value=999)
        sub._chat_actions = chat
        return sub, chat, llm

    def test_enqueues_on_investigation_only(self, tmp_repo, artifact_dir):
        sub, chat, _ = self._build(
            tmp_repo, artifact_dir, llm_response="root cause: x\n\n(no diff block)"
        )
        sub.handle(trip_id=701, payload=_trip_payload(), domain="crypto")
        chat.request_alert.assert_called_once()
        kwargs = chat.request_alert.call_args.kwargs
        assert kwargs["event_type"] == "kill_switch_trip"
        assert kwargs["severity"] == "warning"
        assert kwargs["details"]["trip_id"] == 701
        assert kwargs["details"]["status"] == "investigation_only"
        assert kwargs["details"]["reason"] == "reconciliation_escalation"
        assert kwargs["details"]["domain"] == "crypto"
        assert kwargs["details"]["artifact_path"].endswith("701.json")
        assert kwargs["details"].get("pr_url") is None

    def test_enqueues_on_pr_opened_with_pr_url_and_critical_severity(self, tmp_repo, artifact_dir):
        # Build a real unified diff against the seeded TARGET.md so
        # _patch_applies() passes the git apply --check.
        target = tmp_repo / "TARGET.md"
        original = target.read_text()
        target.write_text(original.replace("beta", "BETA-fixed"))
        diff = subprocess.run(
            ["git", "diff", "TARGET.md"],
            cwd=tmp_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        target.write_text(original)
        response = f"Root cause: BETA.\n\n```diff\n{diff}```\n\nTest plan: yes\n"
        sub, chat, _ = self._build(tmp_repo, artifact_dir, llm_response=response)
        result = sub.handle(trip_id=702, payload=_trip_payload(), domain="crypto")
        assert result.status == "pr_opened"
        chat.request_alert.assert_called_once()
        kwargs = chat.request_alert.call_args.kwargs
        assert kwargs["severity"] == "critical"
        assert kwargs["details"]["status"] == "pr_opened"
        assert kwargs["details"]["pr_url"] == "https://example/pr/1"

    def test_enqueues_on_llm_unavailable(self, tmp_repo, artifact_dir):
        sub, chat, _ = self._build(tmp_repo, artifact_dir, llm_response=None)
        sub.handle(trip_id=703, payload=_trip_payload(), domain="crypto")
        chat.request_alert.assert_called_once()
        kwargs = chat.request_alert.call_args.kwargs
        assert kwargs["details"]["status"] == "llm_unavailable"
        assert kwargs["severity"] == "warning"

    def test_does_not_enqueue_on_filter(self, tmp_repo, artifact_dir):
        # Non-critical reason → filtered before _notify_telegram runs.
        sub, chat, _ = self._build(tmp_repo, artifact_dir, llm_response="ignored")
        sub.handle(trip_id=704, payload=_trip_payload(reason="manual_halt"), domain="crypto")
        chat.request_alert.assert_not_called()

    def test_does_not_enqueue_on_dedup(self, tmp_repo, artifact_dir):
        # Pre-seed a recent artifact so _is_recently_investigated returns True.
        sub, chat, _ = self._build(tmp_repo, artifact_dir, llm_response="x")
        # First trip writes the artifact + enqueues; reset the mock so the
        # second call's assert isn't polluted.
        sub.handle(trip_id=705, payload=_trip_payload(), domain="crypto")
        chat.reset_mock()
        # Same (reason, domain) within 24h → deduped → no _notify_telegram path.
        sub.handle(trip_id=706, payload=_trip_payload(), domain="crypto")
        chat.request_alert.assert_not_called()

    def test_chat_actions_failure_does_not_raise(self, tmp_repo, artifact_dir):
        """ChatActions outage MUST NOT propagate — the investigator owns
        kill-switch response; chatops is best-effort delivery.
        """
        sub, chat, _ = self._build(tmp_repo, artifact_dir, llm_response="no diff")
        chat.request_alert.side_effect = RuntimeError("simulated PG outage")
        # Must not raise.
        result = sub.handle(trip_id=707, payload=_trip_payload(), domain="crypto")
        assert result.status == "investigation_only"

    def test_chat_actions_disabled_with_none_param(self, tmp_repo, artifact_dir):
        """Operator can opt out by passing chat_actions=None explicitly."""
        sub, _, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response="no diff"
        )
        sub._chat_actions = None
        # Should still complete without trying to enqueue.
        result = sub.handle(trip_id=708, payload=_trip_payload(), domain="crypto")
        assert result.status == "investigation_only"


# ────────────────────── Heartbeat watchdog (Phase 2) ──────────────────────
#
# Twice in 24h (2026-05-25 + 2026-05-26) the daemon went silent overnight:
# process alive, PG backend on LISTEN, journal verified working, but NOTIFY
# events stopped reaching the daemon. PR #430 added a 6h restart timer as a
# coarse workaround. Phase 2 (this section) adds in-daemon detection: the
# daemon self-NOTIFYs every HEARTBEAT_INTERVAL_S on a sibling channel and
# raises (forcing a reconnect via _run's existing catch) if no echo within
# HEARTBEAT_TIMEOUT_S.


class TestHeartbeatTick:
    def _build(self):
        from sibyl.learning.kill_switch_investigator import KillSwitchInvestigatorDaemon

        d = KillSwitchInvestigatorDaemon()
        # Stub PG conns — reader_conn supports cursor().execute() (we issue
        # `NOTIFY sibyl_kill_switch_heartbeat 'ping'` on it).
        d._reader_conn = MagicMock()
        d._reader_conn.cursor.return_value.__enter__ = MagicMock(return_value=MagicMock())
        d._reader_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        return d

    def test_sends_heartbeat_when_interval_elapsed(self, monkeypatch):
        from sibyl.learning.kill_switch_investigator import HEARTBEAT_INTERVAL_S

        d = self._build()
        # First call: never sent before, should send.
        d._last_heartbeat_sent_at = 0.0
        d._last_heartbeat_recv_at = 1_000_000.0  # well within timeout window
        monkeypatch.setattr("time.monotonic", lambda: 1_000_000.0 + HEARTBEAT_INTERVAL_S + 1)
        d._heartbeat_tick()
        # _reader_conn.cursor().__enter__().execute should have been called
        # with the NOTIFY statement.
        cur = d._reader_conn.cursor.return_value.__enter__.return_value
        assert cur.execute.call_count == 1
        sql = cur.execute.call_args.args[0]
        assert "NOTIFY sibyl_kill_switch_heartbeat" in sql

    def test_no_send_when_interval_not_elapsed(self, monkeypatch):
        d = self._build()
        # Sent 1s ago, interval is 60s — must not re-send.
        d._last_heartbeat_sent_at = 999.0
        d._last_heartbeat_recv_at = 1_000.0
        monkeypatch.setattr("time.monotonic", lambda: 1_000.0)
        d._heartbeat_tick()
        cur = d._reader_conn.cursor.return_value.__enter__.return_value
        cur.execute.assert_not_called()

    def test_raises_when_no_echo_for_timeout_window(self, monkeypatch):
        from sibyl.learning.kill_switch_investigator import HEARTBEAT_TIMEOUT_S

        d = self._build()
        # Last echo was ages ago, last send just happened (skip the send branch).
        d._last_heartbeat_sent_at = 1_000.0
        d._last_heartbeat_recv_at = 1_000.0
        # Jump forward past the timeout.
        monkeypatch.setattr("time.monotonic", lambda: 1_000.0 + HEARTBEAT_TIMEOUT_S + 1)
        with pytest.raises(RuntimeError, match="heartbeat watchdog"):
            d._heartbeat_tick()

    def test_echo_within_window_does_not_raise(self, monkeypatch):
        from sibyl.learning.kill_switch_investigator import (
            HEARTBEAT_INTERVAL_S,
            HEARTBEAT_TIMEOUT_S,
        )

        d = self._build()
        # Echo received in the recent past, well inside the timeout window.
        d._last_heartbeat_sent_at = 1_000.0
        d._last_heartbeat_recv_at = 1_000.0
        # Move forward enough to trigger a send but NOT a timeout.
        monkeypatch.setattr(
            "time.monotonic",
            lambda: 1_000.0 + max(HEARTBEAT_INTERVAL_S, 0) + 1,
        )
        # Sanity: jump is less than timeout.
        assert HEARTBEAT_INTERVAL_S + 1 < HEARTBEAT_TIMEOUT_S
        d._heartbeat_tick()  # must NOT raise

    def test_send_failure_propagates_for_reconnect(self, monkeypatch):
        """If the NOTIFY write itself fails, propagate — that IS the signal
        the writer-side conn is broken, and _run's catch will reconnect.
        """
        from sibyl.learning.kill_switch_investigator import HEARTBEAT_INTERVAL_S

        d = self._build()
        d._last_heartbeat_sent_at = 0.0
        d._last_heartbeat_recv_at = 1_000.0
        monkeypatch.setattr("time.monotonic", lambda: 1_000.0 + HEARTBEAT_INTERVAL_S + 1)
        # Make the cursor's execute raise — simulates a broken writer conn.
        cur = d._reader_conn.cursor.return_value.__enter__.return_value
        cur.execute.side_effect = RuntimeError("simulated PG outage")
        with pytest.raises(RuntimeError, match="simulated PG outage"):
            d._heartbeat_tick()

    def test_reader_conn_none_at_tick_raises(self, monkeypatch):
        """Defensive: if reader_conn was torn down without sentinel state
        reset, surface the bug rather than silently swallowing.
        """
        from sibyl.learning.kill_switch_investigator import HEARTBEAT_INTERVAL_S

        d = self._build()
        d._reader_conn = None
        d._last_heartbeat_sent_at = 0.0
        d._last_heartbeat_recv_at = 1_000.0
        monkeypatch.setattr("time.monotonic", lambda: 1_000.0 + HEARTBEAT_INTERVAL_S + 1)
        with pytest.raises(RuntimeError, match="reader_conn is None"):
            d._heartbeat_tick()


class TestHeartbeatEchoHandling:
    """`_poll_once` must dispatch heartbeat-channel NOTIFYs to the
    watchdog timer (`_last_heartbeat_recv_at`) and never to `_handle_notify`
    (those are trip events, heartbeats are pings).
    """

    def test_heartbeat_notify_updates_recv_clock_and_skips_dispatch(self, monkeypatch):
        from sibyl.learning.kill_switch_investigator import (
            HEARTBEAT_CHANNEL,
            KillSwitchInvestigatorDaemon,
        )

        d = KillSwitchInvestigatorDaemon()
        d._handle_notify = MagicMock()  # would NOT be called for heartbeat
        d._last_heartbeat_recv_at = 100.0

        # Build a fake conn that returns one heartbeat NOTIFY then nothing.
        heartbeat_notify = MagicMock(channel=HEARTBEAT_CHANNEL, payload="ping")
        d._conn = MagicMock()
        d._conn.notifies = [heartbeat_notify]
        d._conn.poll = MagicMock()

        # select() reports the conn readable.
        monkeypatch.setattr("select.select", lambda *args, **kwargs: ([d._conn], [], []))
        monkeypatch.setattr("time.monotonic", lambda: 999.0)

        d._poll_once()

        assert d._last_heartbeat_recv_at == 999.0
        d._handle_notify.assert_not_called()

    def test_trip_notify_still_dispatched(self, monkeypatch):
        """Regression: heartbeat handling must not affect the trip-event path."""
        from sibyl.learning.kill_switch_investigator import (
            CHANNEL,
            KillSwitchInvestigatorDaemon,
        )

        d = KillSwitchInvestigatorDaemon()
        d._handle_notify = MagicMock()

        trip_notify = MagicMock(channel=CHANNEL, payload='{"id":1,"event_type":"trip"}')
        d._conn = MagicMock()
        d._conn.notifies = [trip_notify]
        d._conn.poll = MagicMock()
        monkeypatch.setattr("select.select", lambda *args, **kwargs: ([d._conn], [], []))

        d._poll_once()
        d._handle_notify.assert_called_once_with('{"id":1,"event_type":"trip"}')


# ── LLM-diff corruption hardening (trip #324, 2026-06-04) ──────────────
#
# Economics trip #324's auto-investigation produced a CORRECT fix but
# emitted it as a unified diff whose blank CONTEXT line lost its leading
# space (a markdown round-trip / LLM artifact). `git apply` reported
# "corrupt patch at line 38" and the good fix died as investigation_only.
# These tests pin the repair: blank hunk-body lines are re-spaced before
# the apply check, so a well-reasoned diff isn't lost to serialization.


class TestDiffCorruptionHardening:
    def _corrupt_blank_context_diff(self, repo: Path) -> str:
        """A real git diff against a file with a blank line, then strip the
        leading space off the blank CONTEXT line (the #324 corruption)."""
        f = repo / "MULTI.md"
        f.write_text("one\n\nthree\n")  # line 2 is intentionally blank
        subprocess.run(["git", "add", "MULTI.md"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "multi"], cwd=repo, check=True)
        f.write_text("one\n\nTHREE\n")  # change line 3; line 2 stays blank context
        diff = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        f.write_text("one\n\nthree\n")  # restore working copy
        # git emits the blank context line as " \n" (leading space); the
        # corruption is its loss → a bare "\n".
        assert " \n" in diff, "expected a blank context line in the diff"
        corrupt = diff.replace(" \n", "\n")
        return corrupt

    def test_corrupt_blank_context_line_normalized_and_applies(
        self, tmp_repo, artifact_dir
    ) -> None:
        corrupt = self._corrupt_blank_context_diff(tmp_repo)
        response = f"Root cause: line 3.\n\n```diff\n{corrupt}```\n"
        sub, _, _ = _make_subscriber(
            repo=tmp_repo, artifact_dir=artifact_dir, llm_response=response
        )
        extracted = sub._extract_unified_diff(response)
        assert extracted is not None
        # The blank hunk-body line must be re-spaced (no bare empty line
        # inside the hunk) and the patch must now pass git apply --check.
        assert sub._patch_applies(extracted) is True

    def test_miscounted_hunk_header_applies_via_recount(self, tmp_repo, artifact_dir) -> None:
        """Faithful trip-#324 reproduction: a diff whose @@ line-counts are
        wrong (the LLM declared more body lines than it emitted) fails plain
        ``git apply`` with 'corrupt patch at line N'. The --recount flag in
        _patch_applies must recompute the counts so the otherwise-correct
        fix is not lost to investigation_only."""
        target = tmp_repo / "TARGET.md"
        original = target.read_text()
        target.write_text("alpha\nBETA\ngamma\n")
        diff = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=tmp_repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        target.write_text(original)
        # Mangle the hunk header counts (as #324's LLM did): claim 99 lines.
        corrupt = diff.replace("@@ -1,3 +1,3 @@", "@@ -1,6 +1,99 @@")
        assert "@@ -1,6 +1,99 @@" in corrupt

        sub, _, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)
        extracted = sub._extract_unified_diff(f"```diff\n{corrupt}```\n")
        assert extracted is not None
        # Plain `git apply --check` would fail 'corrupt patch'; --recount
        # rescues it.
        assert sub._patch_applies(extracted) is True

    def test_normalize_diff_respaces_blank_hunk_lines(self, tmp_repo, artifact_dir) -> None:
        sub, _, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)
        patch = (
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1,3 +1,3 @@\n"
            " import os\n"
            "\n"  # blank CONTEXT line, corrupted (no leading space)
            "-old = 1\n"
            "+new = 1\n"
        )
        fixed = sub._normalize_diff(patch)
        lines = fixed.split("\n")
        # The blank context line (between the @@ and the -/+ lines) is now " ".
        assert " import os" in lines
        assert lines[lines.index(" import os") + 1] == " "
        # Header lines untouched.
        assert "--- a/x.py" in lines
        assert "@@ -1,3 +1,3 @@" in lines

    def test_normalize_diff_preserves_trailing_newline_and_headers(
        self, tmp_repo, artifact_dir
    ) -> None:
        sub, _, _ = _make_subscriber(repo=tmp_repo, artifact_dir=artifact_dir)
        # A genuinely-empty line OUTSIDE any hunk (between two file headers)
        # must NOT be turned into a space — only hunk-body blanks are repaired.
        patch = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
        fixed = sub._normalize_diff(patch)
        assert fixed.endswith("\n")
        assert fixed.count("\n") == patch.count("\n")  # no spurious lines added


# ── pr_url writeback (2026-08-05 meta-loop measurement) ────────────────


class TestPrUrlWriteback:
    """The trip→PR join the application resolver needs: 114 investigations were
    invisible to playbook outcome-scoring because pr_url died in a Telegram
    message. After a successful PR open, the packet artifact carries it."""

    def _clean_diff_response(self, tmp_repo) -> str:
        target = tmp_repo / "TARGET.md"
        original = target.read_text()
        target.write_text("alpha\nBETA\ngamma\n")
        diff = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=tmp_repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        target.write_text(original)
        return f"Root cause: BETA matters.\n\n```diff\n{diff}```\n\nTest plan: vibes\n"

    def test_packet_artifact_gains_pr_url_after_pr_open(self, tmp_repo, artifact_dir):
        sub, _, _runner = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response=self._clean_diff_response(tmp_repo),
        )
        result = sub.handle(trip_id=440, payload=_trip_payload(), domain="crypto")
        assert result.status == "pr_opened"
        packet = json.loads((artifact_dir / "440.json").read_text())
        assert packet["pr_url"] == "https://example/pr/1"
        assert packet["pr_opened_at"]  # ISO timestamp present

    def test_no_pr_means_no_pr_url_key(self, tmp_repo, artifact_dir):
        sub, _, _runner = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response="root cause: x\n\n_no diff_\n",
        )
        result = sub.handle(trip_id=441, payload=_trip_payload(), domain="crypto")
        assert result.status == "investigation_only"
        packet = json.loads((artifact_dir / "441.json").read_text())
        assert "pr_url" not in packet

    def test_writeback_failure_is_fail_soft(self, tmp_repo, artifact_dir, monkeypatch):
        sub, _, _runner = _make_subscriber(
            repo=tmp_repo,
            artifact_dir=artifact_dir,
            llm_response=self._clean_diff_response(tmp_repo),
        )

        def boom(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(sub, "_record_pr_url", boom, raising=False)
        # A writeback failure must not demote a successful investigation...
        # actually _record_pr_url is fail-soft INTERNALLY; patching it to raise
        # simulates the underlying write failing — handle() must still succeed.
        result = sub.handle(trip_id=442, payload=_trip_payload(), domain="crypto")
        assert result.status == "pr_opened"


class TestTailTradeLogDomainFilter:
    """_tail_trade_log must exclude domain-less and foreign-domain records (equity-snapshot contamination fix)."""

    def _make_sub(self, tmp_path: Path, trade_log: Path) -> KillSwitchInvestigatorSubscriber:
        repo = tmp_path / "repo"
        repo.mkdir(exist_ok=True)
        artifact = tmp_path / "artifacts"
        artifact.mkdir(exist_ok=True)
        sub, _, _ = _make_subscriber(repo=repo, artifact_dir=artifact, trade_log=trade_log)
        return sub

    def test_domainless_record_excluded(self, tmp_path: Path) -> None:
        """equity_snapshot records carry no domain field — they must be filtered out."""
        trade_log = tmp_path / "trades.jsonl"
        trade_log.write_text(
            json.dumps({"event": "equity_snapshot", "data": {"equity_cents": 5, "trade_count": 711}}) + "\n"
            + json.dumps({"event": "ORDER_FILL", "domain": "nhl", "contract_id": "KXNHLGAME-X"}) + "\n"
        )
        sub = self._make_sub(tmp_path, trade_log)
        result = sub._tail_trade_log("nhl")
        assert len(result) == 1
        assert result[0].get("domain") == "nhl"

    def test_foreign_domain_excluded(self, tmp_path: Path) -> None:
        """Records from a different domain (e.g. NFL signals written to the same log) are excluded."""
        trade_log = tmp_path / "trades.jsonl"
        trade_log.write_text(
            json.dumps({"event": "SIGNAL", "domain": "nfl", "contract_id": "KXNFLGAME-Y"}) + "\n"
            + json.dumps({"event": "SIGNAL", "domain": "nhl", "contract_id": "KXNHLGAME-X"}) + "\n"
        )
        sub = self._make_sub(tmp_path, trade_log)
        result = sub._tail_trade_log("nhl")
        assert len(result) == 1
        assert result[0]["domain"] == "nhl"

    def test_none_domain_returns_all_records(self, tmp_path: Path) -> None:
        """When domain=None filtering is disabled; all records are returned."""
        trade_log = tmp_path / "trades.jsonl"
        trade_log.write_text(
            json.dumps({"event": "equity_snapshot", "data": {}}) + "\n"
            + json.dumps({"event": "SIGNAL", "domain": "nhl"}) + "\n"
        )
        sub = self._make_sub(tmp_path, trade_log)
        result = sub._tail_trade_log(None)
        assert len(result) == 2
