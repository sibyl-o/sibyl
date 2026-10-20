"""The kill-switch investigator's prompt is budgeted, and an over-budget prompt is refused.

10-17 trip 4099 (nhl drawdown): the packet was 1,268,407 bytes, ``paper_state``
alone 677,533 chars (``pnl_history`` held 10,000 points) and ``journalctl_tail``
157,962. The prompt went to ``claude --print`` and then to Ollama (num_ctx
16384), which truncated it to a 16k-token fragment and timed out after 15 min.
The fixture below reproduces that shape: the trip's section sizes, its
``paper_state`` keys and its ``kill_switch`` latch.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sibyl.learning import claude_print_invoker as cpi
from sibyl.learning import kill_switch_investigator as ksi
from sibyl.learning.kill_switch_investigator import KillSwitchInvestigatorSubscriber


@pytest.fixture(autouse=True)
def _clear_singleton():
    ksi.reset_subscriber()
    yield
    ksi.reset_subscriber()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    rules = r / ".claude" / "rules"
    rules.mkdir(parents=True)
    (rules / "risk.md").write_text("# Risk rules\n- never bypass\n")
    (rules / "kalshi-betting.md").write_text("# Kalshi\n- dedup\n")
    return r


@pytest.fixture
def artifact_dir(tmp_path: Path) -> Path:
    d = tmp_path / "artifacts"
    d.mkdir()
    return d


def _paper_state_4099() -> dict[str, Any]:
    positions = {
        f"KXNHLGAME-26OCT{17 + i % 4}T{i:02d}-T{i:02d}": {
            "side": "yes",
            "quantity": 15,
            "fills_fifo": [[56, 15]],
            "mark_cents": 55,
        }
        for i in range(12)
    }
    return {
        "initial_equity_cents": 100000,
        "cash_cents": 40000,
        "realized_pnl_cents": -11000,
        "unrealized_pnl_cents": -3588,
        "day_start_equity_cents": 94940,
        "trade_count": 120,
        "winning_trades": 51,
        "cumulative_fees_cents": 1234,
        "positions": positions,
        "start_time": "2026-10-01T00:00:00.000000+00:00",
        "pnl_history": [
            {
                "ts": f"2026-10-10T06:{i // 60 % 60:02d}:{i % 60:02d}.232674+00:00",
                "equity_cents": 95421 - (i % 997),
            }
            for i in range(10_000)
        ],
        "kill_switch": {
            "triggered": True,
            "trigger_reason": "drawdown 10.04% >= 10.00%",
            "peak_equity_cents": 94940,
            "current_equity_cents": 85412,
            "day_start_equity_cents": 94940,
            "current_day": "2026-10-17",
            "consecutive_errors": 0,
        },
        "drawdown": {
            "peak_equity_cents": 94940,
            "current_equity_cents": 85412,
            "max_drawdown_pct": 0.1004,
            "last_day_equity": 94940,
        },
        "tracked_orders": [
            {
                "order_id": f"order-{i:04d}",
                "contract_id": "KXNHLGAME-26OCT17BUFMTL-BUF",
                "side": "no",
                "price_cents": 56,
                "quantity": 16,
                "status": "open",
            }
            for i in range(18)
        ],
    }


def _journal_158k() -> str:
    return "".join(
        f"2026-10-17T00:{i // 60 % 60:02d}:{i % 60:02d}-0400 gmk sibyl-paper[1]: line {i:05d} "
        + "x" * 60
        + "\n"
        for i in range(1_600)
    )


def _audit_rows(n: int = 200) -> list[dict[str, Any]]:
    return [
        {
            "event_type": "RISK_CHECK",
            "timestamp": "2026-10-17T00:20:00+00:00",
            "domain": "nhl",
            "data": {"layer": "KillSwitch", "seq": i, "pad": "y" * 250},
        }
        for i in range(n)
    ]


def _subscriber(
    repo: Path,
    artifact_dir: Path,
    *,
    response: str | None = "root cause: drawdown\n",
    paper_state: dict[str, Any] | None = None,
    journal: str = "",
) -> tuple[KillSwitchInvestigatorSubscriber, MagicMock]:
    llm = MagicMock(return_value=(response, "claude" if response else "none"))

    def _run(cmd, **kwargs):
        if cmd and cmd[0] == "journalctl":
            return subprocess.CompletedProcess(cmd, 0, stdout=journal, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    sub = KillSwitchInvestigatorSubscriber(
        repo_dir=repo,
        artifact_dir=artifact_dir,
        audit_jsonl_path=repo / "missing-audit.jsonl",
        trade_log_path=repo / "missing-trades.jsonl",
        llm_caller=llm,
        subprocess_runner=MagicMock(side_effect=_run),
        db=None,
        telegram_lib_path=str(repo / "nope.sh"),
        chat_actions=None,
    )
    sub._read_paper_state = lambda _domain: paper_state  # type: ignore[method-assign]
    return sub, llm


def _payload() -> dict[str, Any]:
    return {
        "reason": "drawdown",
        "value": 0.10035812091847483,
        "threshold": 0.1,
        "orders_open": 20,
        "positions_open": 12,
        "peak_equity_cents": 94940,
        "equity_at_trigger_cents": 85412,
    }


def _packet_from_prompt(prompt: str) -> dict[str, Any]:
    body = prompt.split("```json\n", 1)[1].split("\n```", 1)[0]
    loaded: dict[str, Any] = json.loads(body)
    return loaded


# ── the 4099 shape ────────────────────────────────────────────────────


class TestTheTenSeventeenPacket:
    def test_prompt_fits_the_budget_and_keeps_the_evidence(self, repo, artifact_dir):
        sub, llm = _subscriber(
            repo, artifact_dir, paper_state=_paper_state_4099(), journal=_journal_158k()
        )
        with patch.object(sub, "_tail_audit_jsonl", return_value=_audit_rows()):
            result = sub.handle(trip_id=4099, payload=_payload(), domain="nhl")

        assert result.status == "investigation_only"
        llm.assert_called_once()
        prompt = llm.call_args.args[0]
        assert cpi.max_prompt_tokens(prompt) <= ksi._PROMPT_MAX_BYTES

        sent = _packet_from_prompt(prompt)
        ps = sent["paper_state"]
        # The latch and its reason, the book's positions and its orders survive.
        assert ps["kill_switch"]["trigger_reason"] == "drawdown 10.04% >= 10.00%"
        assert ps["kill_switch"]["triggered"] is True
        assert len(ps["positions"]) == 12
        assert len(ps["tracked_orders"]) == 18
        assert ps["drawdown"]["max_drawdown_pct"] == 0.1004
        # The 10,000-point equity path is summarised, not dropped.
        hist = ps["pnl_history"]
        assert hist["n_points"] == 10_000
        assert hist["min_equity_cents"] == 95421 - 996
        assert hist["max_equity_cents"] == 95421
        assert hist["tail"][-1]["equity_cents"] == 95421 - (9_999 % 997)
        assert len(hist["tail"]) == ksi._PNL_HISTORY_TAIL
        # The newest journal line and the newest audit row survive.
        assert sent["journalctl_tail"].endswith("line 01599 " + "x" * 60 + "\n")
        assert sent["audit_tail"][-1]["data"]["seq"] == 199
        # The trim is declared to the model, not silent.
        trimmed = sent["prompt_budget"]["trimmed"]
        assert set(trimmed) == {"paper_state", "journalctl_tail", "audit_tail"}

    def test_on_disk_packet_stays_full(self, repo, artifact_dir):
        sub, _ = _subscriber(
            repo, artifact_dir, paper_state=_paper_state_4099(), journal=_journal_158k()
        )
        sub.handle(trip_id=4099, payload=_payload(), domain="nhl")
        on_disk = json.loads((artifact_dir / "4099.json").read_text())
        assert len(on_disk["paper_state"]["pnl_history"]) == 10_000
        assert on_disk["journalctl_tail"] == _journal_158k()
        assert "prompt_budget" not in on_disk
        # What was actually sent is what is saved as the prompt.
        assert (
            cpi.max_prompt_tokens((artifact_dir / "4099.prompt.md").read_text())
            <= ksi._PROMPT_MAX_BYTES
        )


# ── refusal ───────────────────────────────────────────────────────────


class TestOverBudgetIsRefused:
    def test_over_budget_prompt_never_reaches_the_llm(self, repo, artifact_dir):
        # A rules file the budget does not trim pushes the prompt over.
        over_chars = ksi._PROMPT_MAX_BYTES + 1
        (repo / ".claude" / "rules" / "risk.md").write_text("r" * over_chars)
        sub, llm = _subscriber(repo, artifact_dir)
        result = sub.handle(trip_id=4100, payload=_payload(), domain="nhl")

        llm.assert_not_called()
        assert result.status == "prompt_over_budget"
        assert result.note is not None and result.note.startswith("prompt_over_budget")
        assert sub.prompt_refused_count == 1
        body = (artifact_dir / "4100.response.md").read_text()
        assert "provider=refused" in body
        assert "prompt_over_budget" in body
        # The packet artifact is still written.
        assert (artifact_dir / "4100.json").is_file()

    def test_refusal_is_announced_with_its_name(self, repo, artifact_dir):
        over_chars = ksi._PROMPT_MAX_BYTES + 1
        (repo / ".claude" / "rules" / "risk.md").write_text("r" * over_chars)
        sub, _ = _subscriber(repo, artifact_dir)
        with patch.object(sub, "_notify_telegram") as notify:
            sub.handle(trip_id=4101, payload=_payload(), domain="nhl")
        notify.assert_called_once()
        assert notify.call_args.kwargs["status"] == "prompt_over_budget"
        assert notify.call_args.kwargs["note"].startswith("prompt_over_budget")

    def test_prompt_exactly_at_the_budget_is_sent(self, repo, artifact_dir):
        sub, llm = _subscriber(repo, artifact_dir)
        base = sub._build_prompt(sub._build_packet(4102, _payload(), domain="nhl", created_at=None))
        max_chars = ksi._PROMPT_MAX_BYTES
        pad = max_chars - len(base.encode("utf-8"))
        risk = repo / ".claude" / "rules" / "risk.md"
        risk.write_text(risk.read_text() + "r" * pad)
        assert ksi._prompt_over_budget("x" * max_chars) is None
        assert ksi._prompt_over_budget("x" * (max_chars + 1)) is not None
        result = sub.handle(trip_id=4102, payload=_payload(), domain="nhl")
        llm.assert_called_once()
        assert result.status != "prompt_over_budget"

    def test_the_10_17_prompt_size_is_refused(self):
        # 1,274,388 chars is what trip 4099 actually sent.
        reason = ksi._prompt_over_budget("x" * 1_274_388)
        assert reason is not None and "bytes=1274388" in reason

    def test_ceiling_leaves_reply_room_in_claudes_window(self):
        # Panel r1: a byte bound, not an average ratio. Tokens <= bytes, so the
        # largest allowed prompt leaves 10k tokens of claude's 200k window.
        assert ksi._PROMPT_MAX_BYTES == 190_000
        assert ksi._PROMPT_MAX_BYTES + 10_000 <= 200_000

    def test_ci_retry_prompt_is_budgeted(self, repo, artifact_dir):
        sub, _ = _subscriber(repo, artifact_dir)
        packet = {
            "trip_id": 1,
            "paper_state": _paper_state_4099(),
            "journalctl_tail": _journal_158k(),
        }
        prompt = sub._build_ci_retry_prompt(
            trip_id=1,
            pr_url="https://example/pr/1",
            reason="drawdown",
            domain="nhl",
            packet=packet,
            base_response="prev",
            failed_checks="lint",
            attempt=1,
        )
        assert cpi.max_prompt_tokens(prompt) <= ksi._PROMPT_MAX_BYTES
        assert len(packet["paper_state"]["pnl_history"]) == 10_000  # input not mutated

    def test_ci_retry_over_budget_skips_the_llm(self, repo, artifact_dir):
        sub, llm = _subscriber(repo, artifact_dir)
        over = "f" * (ksi._PROMPT_MAX_BYTES + 1)
        with patch.object(sub, "_pr_head_ref", return_value="claude/x"):
            ok = sub._retry_fix_loop(
                pr_url="https://example/pr/1",
                trip_id=1,
                reason="drawdown",
                domain="nhl",
                packet={"trip_id": 1},
                base_response="prev",
                failed_checks=over,
            )
        assert ok is False
        llm.assert_not_called()


# ── the default caller opts into the Ollama guard ─────────────────────


class TestDefaultCaller:
    def test_default_llm_caller_refuses_ollama_overflow(self, repo, artifact_dir):
        sub = KillSwitchInvestigatorSubscriber(
            repo_dir=repo,
            artifact_dir=artifact_dir,
            db=None,
            chat_actions=None,
            telegram_lib_path=str(repo / "nope.sh"),
            subprocess_runner=MagicMock(
                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")
            ),
            audit_jsonl_path=repo / "a.jsonl",
            trade_log_path=repo / "t.jsonl",
        )
        with patch.object(ksi, "call_llm", return_value=(None, "none")) as mock_llm:
            sub.handle(trip_id=4103, payload=_payload(), domain="nhl")
        mock_llm.assert_called_once()
        assert mock_llm.call_args.kwargs["refuse_ollama_over_context"] is True
        assert mock_llm.call_args.kwargs["timeout_s"] == ksi._CLAUDE_TIMEOUT_S


# ── section budget primitives ─────────────────────────────────────────


class TestSectionBudget:
    def test_small_packet_is_returned_unchanged(self):
        packet = {"trip_id": 1, "paper_state": {"cash_cents": 1}, "journalctl_tail": "a\nb\n"}
        out = ksi._budget_packet_for_prompt(packet)
        assert out == packet
        assert "prompt_budget" not in out

    def test_section_exactly_at_budget_is_untouched(self, monkeypatch):
        rows = [{"i": i} for i in range(10)]
        size = ksi._section_chars("audit_tail", rows)
        monkeypatch.setitem(ksi._PROMPT_SECTION_BUDGET_CHARS, "audit_tail", size)
        at_budget = ksi._budget_packet_for_prompt({"audit_tail": rows})
        assert at_budget == {"audit_tail": rows}
        assert "prompt_budget" not in at_budget
        monkeypatch.setitem(ksi._PROMPT_SECTION_BUDGET_CHARS, "audit_tail", size - 1)
        out = ksi._budget_packet_for_prompt({"audit_tail": rows})
        assert out["audit_tail"] == rows[1:]
        assert out["prompt_budget"]["trimmed"]["audit_tail"]["kept_items"] == 9

    def test_tail_list_keeps_the_newest_and_never_the_whole_list_at_zero(self):
        rows = [{"i": i, "pad": "z" * 100} for i in range(50)]
        assert ksi._tail_list("k", rows, 10) == []
        kept = ksi._tail_list("k", rows, ksi._section_chars("k", rows[-3:]))
        assert kept == rows[-3:]

    def test_tail_str_keeps_whole_newest_lines(self):
        text = "".join(f"line{i:03d}\n" for i in range(100))
        # Cut mid-line: the partial line is dropped, never sent half-written.
        assert ksi._tail_str(text, 25) == "line097\nline098\nline099\n"
        # Cut exactly on a line boundary: nothing extra is dropped.
        assert ksi._tail_str(text, 24) == "line097\nline098\nline099\n"
        assert ksi._tail_str(text, 23) == "line098\nline099\n"
        assert ksi._tail_str(text, len(text)) == text

    def test_short_pnl_history_is_left_as_a_list(self, monkeypatch):
        monkeypatch.setitem(ksi._PROMPT_SECTION_BUDGET_CHARS, "paper_state", 10)
        hist = [{"ts": str(i), "equity_cents": i} for i in range(ksi._PNL_HISTORY_TAIL)]
        out = ksi._budget_packet_for_prompt({"paper_state": {"pnl_history": hist}})
        assert out["paper_state"]["pnl_history"] == hist


# ── fold F1: an Ollama refusal reaches the operator by name ──────────


class TestOllamaRefusalReachesTheOperator:
    def test_claude_failure_plus_ollama_refusal_is_named(self, repo, artifact_dir, monkeypatch):
        monkeypatch.chdir(repo)
        # Over Ollama's window, well under the whole-prompt ceiling.
        (repo / ".claude" / "rules" / "risk.md").write_text("r\n" * 15_000)
        sub = KillSwitchInvestigatorSubscriber(
            repo_dir=repo,
            artifact_dir=artifact_dir,
            db=None,
            chat_actions=None,
            telegram_lib_path=str(repo / "nope.sh"),
            subprocess_runner=MagicMock(
                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")
            ),
            audit_jsonl_path=repo / "a.jsonl",
            trade_log_path=repo / "t.jsonl",
        )
        with (
            patch("sibyl.learning.claude_print_invoker.call_claude", return_value=None),
            patch("urllib.request.urlopen") as mock_open,
            patch.object(sub, "_notify_telegram") as notify,
        ):
            result = sub.handle(trip_id=4110, payload=_payload(), domain="nhl")
        mock_open.assert_not_called()
        assert result.status == "llm_unavailable"
        assert result.note is not None
        assert result.note.startswith("claude failed; ollama refused: prompt_exceeds_context")
        assert notify.call_args.kwargs["status"] == "llm_unavailable"
        assert notify.call_args.kwargs["note"] == result.note
        body = (artifact_dir / "4110.response.md").read_text()
        assert "provider=ollama_refused" in body
        assert "prompt_exceeds_context" in body
        assert "ollama both failed" not in body

    def test_plain_failure_keeps_the_old_message(self, repo, artifact_dir):
        # Control: both providers failing without a refusal is unchanged.
        sub, _ = _subscriber(repo, artifact_dir, response=None)
        with patch.object(sub, "_notify_telegram") as notify:
            result = sub.handle(trip_id=4111, payload=_payload(), domain="nhl")
        assert result.status == "llm_unavailable"
        assert result.note is None
        assert notify.call_args.kwargs.get("note") is None
        body = (artifact_dir / "4111.response.md").read_text()
        assert "claude --print AND ollama both failed" in body


# ── fold F3: a text section is cut to its longest fitting suffix ──────


def _wide_journal(ch: str) -> str:
    # 2,000 lines of 56 raw chars: 112,000 chars, escape ratio >= 2 for ch.
    return "".join(f"{ch * 50} line\n" for _ in range(2_000))


class TestTextSectionIsMaximal:
    @pytest.mark.parametrize("ch", ["日", "\U0001f534", "\x01", '"', "x"])
    def test_keeps_the_longest_whole_line_suffix_that_fits(self, ch):
        text = _wide_journal(ch)
        budget = ksi._PROMPT_SECTION_BUDGET_CHARS["journalctl_tail"]
        out = ksi._cap_text_section("journalctl_tail", text, budget)
        lines = text.splitlines(keepends=True)
        kept = len(out.splitlines(keepends=True))
        assert kept > 0
        assert text.endswith(out)
        assert out == "".join(lines[-kept:])
        assert ksi._section_chars("journalctl_tail", out) <= budget
        # One more line would not fit: the cut is maximal, not an overshoot.
        assert ksi._section_chars("journalctl_tail", "".join(lines[-(kept + 1) :])) > budget

    def test_a_newest_line_larger_than_the_budget_still_gives_empty(self):
        # Documented: whole lines only; a single oversized newest line is dropped.
        text = "a\n" * 10 + "z" * 40_000 + "\n"
        assert ksi._cap_text_section("journalctl_tail", text, 35_000) == ""

    def test_a_suffix_exactly_at_the_budget_is_kept(self):
        text = _wide_journal("日")
        lines = text.splitlines(keepends=True)
        exact = "".join(lines[-40:])
        budget = ksi._section_chars("journalctl_tail", exact)
        assert ksi._cap_text_section("journalctl_tail", text, budget) == exact
        assert ksi._cap_text_section("journalctl_tail", text, budget - 1) == "".join(lines[-39:])


# ── panel r1 fold ─────────────────────────────────────────────────────


class TestPanelR1:
    def test_whole_prompt_ceiling_is_a_byte_bound(self):
        assert ksi._prompt_over_budget("7" * ksi._PROMPT_MAX_BYTES) is None
        reason = ksi._prompt_over_budget("7" * (ksi._PROMPT_MAX_BYTES + 1))
        assert reason is not None
        assert reason.startswith(f"prompt_over_budget: bytes=190001 > max={ksi._PROMPT_MAX_BYTES}")
        # The chars/1.5 ceiling admitted 225,000 digits (~225k tokens, over
        # claude's 200k window) and 63,334 CJK chars counted as 42k tokens.
        assert ksi._prompt_over_budget("7" * 225_000) is not None
        assert ksi._prompt_over_budget("\u65e5" * (ksi._PROMPT_MAX_BYTES // 3 + 1)) is not None

    def test_ci_retry_refusal_is_counted_once(self, repo, artifact_dir, monkeypatch):
        # More than one attempt, so "once" is observable (the constant is 1 today).
        monkeypatch.setattr(ksi, "_CI_RETRY_MAX_ATTEMPTS", 3)
        sub, llm = _subscriber(repo, artifact_dir)
        over = "f" * (ksi._PROMPT_MAX_BYTES + 1)
        with patch.object(sub, "_pr_head_ref", return_value="claude/x"):
            ok = sub._retry_fix_loop(
                pr_url="https://example/pr/1",
                trip_id=1,
                reason="drawdown",
                domain="nhl",
                packet={"trip_id": 1},
                base_response="prev",
                failed_checks=over,
            )
        assert ok is False
        llm.assert_not_called()
        assert sub.prompt_refused_count == 1

    def test_unsupported_over_budget_section_is_declared(self, monkeypatch):
        monkeypatch.setitem(ksi._PROMPT_SECTION_BUDGET_CHARS, "related_events", 10)
        value = {"a": "b" * 50}
        out = ksi._budget_packet_for_prompt({"related_events": value})
        assert out["related_events"] == value
        detail = out["prompt_budget"]["trimmed"]["related_events"]
        assert detail["kept"] == "untrimmed (unsupported type); whole-prompt ceiling applies"
        assert detail["to_chars"] == detail["from_chars"]
