"""Tests for SupervisorAnalyst."""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock, patch

import pytest

from sibyl.supervisor.analyst import (
    SupervisorAnalyst,
    _build_state_summary,
    _run_with_timeout,
)
from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.state import PendingRefit, SupervisorState


class TestBuildStateSummary:
    def test_includes_paper_states(self, tmp_path):
        state = SupervisorState()
        # Write a paper state
        (tmp_path / "paper_economics_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 105_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 20,
                    "winning_trades": 12,
                }
            )
        )
        summary = _build_state_summary(state, tmp_path)
        assert "paper_economics_state" in summary
        assert "105" in summary or "$1050" in summary

    def test_includes_pending_refits(self, tmp_path):
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="low acc",
                confidence=0.8,
                accuracy_posterior=0.48,
                n_observations=50,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        summary = _build_state_summary(state, tmp_path)
        assert "crypto" in summary
        assert "low acc" in summary

    def test_truncation(self, tmp_path):
        """Summary is truncated to 1500 chars."""
        state = SupervisorState()
        summary = _build_state_summary(state, tmp_path)
        assert len(summary) <= 1500

    def test_includes_lessons_when_available(self, tmp_path):
        """P2-1: synthesizer + anomaly + auto-promotion lessons surface
        in the diagnostic prompt context (caps balance prompt budget)."""
        from datetime import UTC, datetime
        from unittest.mock import MagicMock

        state = SupervisorState()

        # Build fake lessons mirroring the real Lesson dataclass shape
        def _lesson(kind, summary, domain="equities"):
            lesson = MagicMock()
            lesson.kind = kind
            lesson.summary = summary
            lesson.domain = domain
            lesson.created_at = datetime.now(UTC)
            return lesson

        synth_lessons = [_lesson("synthesis", "weekly: top theme = vol regime shift")]
        anomaly_lessons = [
            _lesson("anomaly", "settlement_loss: AAPL -$50 prediction off"),
            _lesson("anomaly", "drift: feature x PSI=0.4", domain="crypto"),
        ]
        promote_lessons = [_lesson("auto_promotion", "promoted equities_v8 to shadow_production")]

        fake_store = MagicMock()

        def _list_recent(*, days, kinds, limit, **kwargs):
            kind = kinds[0]
            if kind == "synthesis":
                return synth_lessons
            if kind == "anomaly":
                return anomaly_lessons
            if kind == "auto_promotion":
                return promote_lessons
            return []

        fake_store.list_recent.side_effect = _list_recent

        with patch("sibyl.learning.lessons.LessonsStore", return_value=fake_store):
            summary = _build_state_summary(state, tmp_path)

        assert "Recent lessons" in summary
        assert "synthesis: weekly: top theme" in summary
        assert "anomaly[equities]: settlement_loss" in summary
        assert "anomaly[crypto]: drift" in summary
        assert "auto-promote[equities]: promoted equities_v8" in summary

    def test_lessons_failure_does_not_crash_summary(self, tmp_path):
        """LessonsStore outage must not break the digest."""
        state = SupervisorState()
        with patch(
            "sibyl.learning.lessons.LessonsStore",
            side_effect=RuntimeError("PG down"),
        ):
            # Should not raise
            summary = _build_state_summary(state, tmp_path)
        assert isinstance(summary, str)

    def test_lessons_hang_does_not_block_summary(self, tmp_path, caplog):
        """A wedged lessons DB (SELECT stuck on a table lock, no
        statement_timeout) must NOT hang the digest past its systemd start
        timeout — it degrades to a digest without lessons (OPS #1354).

        The pre-fix bare-except caught an *outage* but not a *hang*: this is
        the regression guard for the wall-clock bound.
        """
        state = SupervisorState()
        fake_store = MagicMock()

        def _slow_list_recent(*, days, kinds, limit, **kwargs):
            time.sleep(5.0)  # simulate a SELECT blocked on ACCESS EXCLUSIVE
            return []

        fake_store.list_recent.side_effect = _slow_list_recent

        with (
            patch("sibyl.learning.lessons.LessonsStore", return_value=fake_store),
            patch("sibyl.supervisor.analyst._LESSONS_ENRICHMENT_TIMEOUT_S", 0.05),
            caplog.at_level("WARNING"),
        ):
            started = time.monotonic()
            summary = _build_state_summary(state, tmp_path)
            elapsed = time.monotonic() - started

        # Returned promptly (bounded), well before the fake's 5s sleep.
        assert elapsed < 2.0
        assert isinstance(summary, str)
        assert "Recent lessons" not in summary
        assert "lessons enrichment exceeded" in caplog.text


class TestRunWithTimeout:
    def test_returns_value(self):
        assert _run_with_timeout(lambda: 42, 1.0) == 42

    def test_raises_timeout_on_slow_call(self):
        with pytest.raises(TimeoutError):
            _run_with_timeout(lambda: time.sleep(5.0), 0.05)

    def test_propagates_exception(self):
        def boom():
            raise ValueError("kaboom")

        with pytest.raises(ValueError, match="kaboom"):
            _run_with_timeout(boom, 1.0)

    def test_non_positive_timeout_runs_inline(self):
        """timeout<=0 disables the bound (runs in-thread, no watchdog)."""
        assert _run_with_timeout(lambda: "ok", 0) == "ok"


class TestSupervisorAnalyst:
    def test_heuristic_fallback(self, tmp_path):
        """Without Claude, produces heuristic digest."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="low acc",
                confidence=0.8,
                accuracy_posterior=0.48,
                n_observations=50,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        state.save(state_path)

        config = SupervisorConfig(state_path=str(state_path))

        # Ensure no anthropic key
        with patch.dict("os.environ", {}, clear=True):
            analyst = SupervisorAnalyst(
                config=config,
                data_dir=str(tmp_path),
            )
            # Force heuristic path
            analyst._use_llm = False
            digest = analyst.generate_digest()

        assert not digest["used_llm"]
        assert len(digest["diagnosis"]) == 1
        assert digest["diagnosis"][0]["domain"] == "crypto"

    def test_digest_saved_to_file(self, tmp_path):
        """Digest is saved to data/supervisor_digest.json."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"
        SupervisorState().save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
        )
        analyst = SupervisorAnalyst(
            config=config,
            data_dir=str(tmp_path),
        )
        analyst._use_llm = False
        analyst.generate_digest()

        digest_path = tmp_path / "supervisor_digest.json"
        assert digest_path.exists()
        data = json.loads(digest_path.read_text())
        assert "generated_at" in data

    def test_digest_updates_state(self, tmp_path):
        """Digest updates last_analysis timestamp."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"
        SupervisorState().save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
        )
        analyst = SupervisorAnalyst(
            config=config,
            data_dir=str(tmp_path),
        )
        analyst._use_llm = False
        analyst.generate_digest()

        state = SupervisorState.load(state_path)
        assert state.last_analysis != ""


# ── a failed LLM call is visible, never a silent heuristic (2026-10-19) ────
#
# The gmk digest wrote a heuristic for 5+ weeks with the unit green: every
# run 401'd inside the claude CLI, analyst caught it at WARNING, and the
# json said only used_llm=false. An AUTH failure (will not self-heal) now
# logs ERROR with a stable marker, records llm_error in the json, and makes
# `sibyl supervisor digest` exit 1 after writing; a transient error still
# writes the heuristic quietly and exits 0.

_ENVELOPE_401 = (
    '{"type":"result","subtype":"success","is_error":true,"api_error_status":401,'
    '"result":"Failed to authenticate. API Error: 401 OAuth access token has expired",'
    '"usage":{}}'
)
_MARKER = "SUPERVISOR_DIGEST_LLM_FAILED"


class _Popen401:
    def __init__(self, *a, **kw):
        self.returncode = None
        self.pid = 4242

    def communicate(self, input=None, timeout=None):  # noqa: A002
        self.returncode = 1
        return _ENVELOPE_401, ""


def _llm_analyst(tmp_path, client=None):
    state_path = tmp_path / "state.json"
    SupervisorState().save(state_path)
    config = SupervisorConfig(state_path=str(state_path), log_path=str(tmp_path / "log.jsonl"))
    analyst = SupervisorAnalyst(config=config, data_dir=str(tmp_path))
    analyst._use_llm = True
    if client is not None:
        analyst._client = client
    return analyst


def _raising_client(exc):
    client = MagicMock()
    client.messages.create.side_effect = exc
    return client


class TestLlmFailureIsVisible:
    def test_a_401_through_the_REAL_cli_transport_is_marked_and_recorded(
        self, tmp_path, monkeypatch, caplog
    ):
        """Drives the production client (sibyl.claude_cli) end to end with the
        gmk 401 envelope at the Popen boundary — not a hand-made exception."""
        from sibyl.claude_cli import ClaudeCliClient

        monkeypatch.setattr("subprocess.Popen", _Popen401)
        analyst = _llm_analyst(tmp_path, client=ClaudeCliClient())
        with caplog.at_level("WARNING", logger="sibyl.supervisor.analyst"):
            digest = analyst.generate_digest()

        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1
        assert f"{_MARKER} kind=auth" in errors[0].getMessage()
        assert errors[0].exc_info is not None  # the traceback rides the ERROR
        on_disk = json.loads((tmp_path / "supervisor_digest.json").read_text())
        assert on_disk["used_llm"] is False
        assert on_disk["llm_error"]["kind"] == "auth"
        assert "401" in on_disk["llm_error"]["detail"]
        assert digest["llm_error"] == on_disk["llm_error"]
        # the heuristic still rode out — the digest is not killed
        assert "daily_summary" in on_disk
        log_row = json.loads((tmp_path / "log.jsonl").read_text().splitlines()[-1])
        assert log_row["used_llm"] is False
        assert log_row["llm_error"] == "auth"

    @pytest.mark.parametrize("status", [401, 403])
    def test_an_api_mode_auth_status_is_auth(self, tmp_path, caplog, status):
        class _ApiStatusError(Exception):
            status_code = status

        analyst = _llm_analyst(tmp_path, client=_raising_client(_ApiStatusError("denied")))
        with caplog.at_level("WARNING", logger="sibyl.supervisor.analyst"):
            digest = analyst.generate_digest()
        assert digest["llm_error"]["kind"] == "auth"
        assert any(r.levelname == "ERROR" and _MARKER in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("claude CLI exited 1: Overloaded"),
            RuntimeError("claude CLI timed out after 90s"),
            ValueError("Expecting value: line 1 column 1"),  # unparseable reply
        ],
    )
    def test_a_transient_failure_is_recorded_but_not_an_error(self, tmp_path, caplog, exc):
        """Must-survive control: a model hiccup does not page or fail the unit."""
        analyst = _llm_analyst(tmp_path, client=_raising_client(exc))
        with caplog.at_level("WARNING", logger="sibyl.supervisor.analyst"):
            digest = analyst.generate_digest()
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
        assert digest["used_llm"] is False
        assert digest["llm_error"]["kind"] == "error"
        on_disk = json.loads((tmp_path / "supervisor_digest.json").read_text())
        assert on_disk["llm_error"]["kind"] == "error"

    def test_a_successful_call_has_no_llm_error(self, tmp_path):
        reply = MagicMock()
        reply.content = [MagicMock(text='{"diagnosis": [], "daily_summary": "ok"}')]
        client = MagicMock()
        client.messages.create.return_value = reply
        analyst = _llm_analyst(tmp_path, client=client)
        digest = analyst.generate_digest()
        assert digest["used_llm"] is True
        assert "llm_error" not in digest
        log_row = json.loads((tmp_path / "log.jsonl").read_text().splitlines()[-1])
        assert "llm_error" not in log_row

    def test_the_heuristic_by_choice_has_no_llm_error(self, tmp_path):
        analyst = _llm_analyst(tmp_path)
        analyst._use_llm = False
        assert "llm_error" not in analyst.generate_digest()


class TestDigestCliExit:
    """`sibyl supervisor digest` — the unit's exit code is the fail-loud."""

    def _run(self, monkeypatch, digest):
        import typer

        import sibyl.cli.supervisor_cli as cli_mod

        analyst = MagicMock()
        analyst.generate_digest.return_value = digest
        monkeypatch.setattr(cli_mod, "_load_supervisor_config", lambda: SupervisorConfig())
        monkeypatch.setattr("sibyl.llm_budget.LLMBudgetTracker", lambda *a, **k: None)
        monkeypatch.setattr("sibyl.supervisor.analyst.SupervisorAnalyst", lambda **k: analyst)
        try:
            cli_mod.digest_impl()
        except typer.Exit as exc:
            return exc.exit_code
        return 0

    def test_auth_failure_exits_1_after_writing(self, monkeypatch):
        digest = {"used_llm": False, "llm_error": {"kind": "auth", "detail": "401"}}
        assert self._run(monkeypatch, digest) == 1

    @pytest.mark.parametrize(
        "digest",
        [
            {"used_llm": False, "llm_error": {"kind": "error", "detail": "overloaded"}},
            {"used_llm": True},
            {"used_llm": False},
        ],
    )
    def test_anything_else_exits_0(self, monkeypatch, digest):
        assert self._run(monkeypatch, digest) == 0


# ── llm_error is ours, never the model's (verify F-1, 2026-10-19) ──────────
#
# The success path keeps every key of the model's JSON reply. A reply that
# carried its own "llm_error" used to reach digest_impl: a string crashed it
# (AttributeError after the write) and an {"kind": "auth"} dict faked an auth
# failure (exit 1 with used_llm=True).


class TestLlmErrorIsNeverModelAuthored:
    @pytest.mark.parametrize(
        "text",
        [
            '{"diagnosis": [], "daily_summary": "ok", "llm_error": "none"}',
            '{"diagnosis": [], "daily_summary": "ok",'
            ' "llm_error": {"kind": "auth", "detail": "x"}}',
        ],
    )
    def test_a_model_supplied_llm_error_is_dropped(self, tmp_path, text):
        reply = MagicMock()
        reply.content = [MagicMock(text=text)]
        client = MagicMock()
        client.messages.create.return_value = reply
        analyst = _llm_analyst(tmp_path, client=client)
        digest = analyst.generate_digest()
        assert digest["used_llm"] is True
        assert "llm_error" not in digest
        on_disk = json.loads((tmp_path / "supervisor_digest.json").read_text())
        assert "llm_error" not in on_disk
        log_row = json.loads((tmp_path / "log.jsonl").read_text().splitlines()[-1])
        assert "llm_error" not in log_row


class TestDigestCliExitMalformedLlmError:
    """digest_impl reads llm_error defensively: only OUR dict shape fails loud."""

    _run = TestDigestCliExit._run

    @pytest.mark.parametrize("llm_error", ["none", "auth", ["auth"], 1])
    def test_a_non_dict_llm_error_exits_0_without_crashing(self, monkeypatch, llm_error):
        digest = {"used_llm": False, "llm_error": llm_error}
        assert self._run(monkeypatch, digest) == 0

    def test_end_to_end_a_model_authored_auth_dict_exits_0(self, tmp_path, monkeypatch):
        import typer

        import sibyl.cli.supervisor_cli as cli_mod

        reply = MagicMock()
        reply.content = [
            MagicMock(
                text='{"diagnosis": [], "daily_summary": "ok",'
                ' "llm_error": {"kind": "auth", "detail": "x"}}'
            )
        ]
        client = MagicMock()
        client.messages.create.return_value = reply
        analyst = _llm_analyst(tmp_path, client=client)
        monkeypatch.setattr(cli_mod, "_load_supervisor_config", lambda: analyst._config)
        monkeypatch.setattr("sibyl.llm_budget.LLMBudgetTracker", lambda *a, **k: None)
        monkeypatch.setattr("sibyl.supervisor.analyst.SupervisorAnalyst", lambda **k: analyst)
        try:
            cli_mod.digest_impl()
        except typer.Exit as exc:
            pytest.fail(f"model-authored llm_error made digest exit {exc.exit_code}")
