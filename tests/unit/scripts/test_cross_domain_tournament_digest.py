"""Tests for scripts/cross_domain_tournament_digest.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

# Import the script as a module. Lives under scripts/ which isn't a package.
_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "cross_domain_tournament_digest.py"
_spec = importlib.util.spec_from_file_location("cross_domain_tournament_digest", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
digest_module = sys.modules.setdefault(
    "cross_domain_tournament_digest", importlib.util.module_from_spec(_spec)
)
_spec.loader.exec_module(digest_module)


class TestGatherDomainLeaderboards:
    def test_missing_files_marked_not_present(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        out = digest_module._gather_domain_leaderboards()
        for domain in ["equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics"]:
            assert out[domain]["present"] is False
            assert "no state file" in out[domain]["reason"]

    def test_picks_up_present_state_files(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        research_dir = tmp_path / "data" / "research"
        research_dir.mkdir(parents=True)
        (research_dir / "tournament_state_nfl.json").write_text(
            json.dumps(
                {
                    "challengers": {"nfl_v3_baseline": {"active": True}},
                    "rounds": [{"challenger_name": "nfl_v3_baseline", "ic": 0.05}],
                    "last_updated": "2026-05-10T19:30:54+00:00",
                }
            )
        )
        out = digest_module._gather_domain_leaderboards()
        assert out["nfl"]["present"] is True
        assert out["nfl"]["n_challengers"] == 1
        assert out["nfl"]["n_rounds"] == 1
        assert out["nfl"]["challengers"] == ["nfl_v3_baseline"]
        # Other domains still report missing files.
        assert out["mlb"]["present"] is False

    def test_malformed_json_caught(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        research_dir = tmp_path / "data" / "research"
        research_dir.mkdir(parents=True)
        (research_dir / "tournament_state_nfl.json").write_text("not-valid-json")
        out = digest_module._gather_domain_leaderboards()
        assert out["nfl"]["present"] is False
        assert "parse error" in out["nfl"]["reason"]


class TestBuildPrompt:
    def test_prompt_includes_cross_domain_instruction(self):
        prompt = digest_module._build_prompt({}, [], max_hypotheses=3)
        assert "cross-domain" in prompt.lower() or "spans" in prompt.lower() or "span" in prompt
        assert '"hypothesis"' in prompt or "hypothesis" in prompt
        # Max-hypotheses caveat is in the prompt.
        assert "3" in prompt

    def test_prompt_lists_supported_domains(self):
        prompt = digest_module._build_prompt({}, [], max_hypotheses=3)
        for d in ["equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics"]:
            assert d in prompt


class TestParseDigestOutput:
    def test_parses_clean_json(self):
        raw = json.dumps(
            {
                "summary": "test theme",
                "patterns": [{"domains": ["nfl", "mlb"], "headline": "h"}],
                "hypotheses": [
                    {"title": "t", "domain": "mlb", "rationale": "r", "feature_additions": []}
                ],
            }
        )
        parsed = digest_module._parse_digest_output(raw)
        assert parsed is not None
        assert parsed["summary"] == "test theme"
        assert len(parsed["hypotheses"]) == 1

    def test_strips_markdown_fences(self):
        raw = "```json\n" + json.dumps({"summary": "x", "patterns": [], "hypotheses": []}) + "\n```"
        parsed = digest_module._parse_digest_output(raw)
        assert parsed is not None
        assert parsed["summary"] == "x"

    def test_falls_back_to_brace_extraction(self):
        # Some preamble text then a JSON object then a postamble.
        raw = "Here is your answer: " + json.dumps({"summary": "y", "ok": True}) + " — done!"
        parsed = digest_module._parse_digest_output(raw)
        assert parsed is not None
        assert parsed["summary"] == "y"

    def test_returns_none_on_garbage(self):
        assert digest_module._parse_digest_output("absolute garbage no json") is None

    def test_returns_none_on_non_object_json(self):
        # An array is valid JSON but not a dict — reject.
        assert digest_module._parse_digest_output("[1, 2, 3]") is None


class TestMainSkipLlm:
    """Unit tests for the CLI entry-point. ``_gather_recent_lessons`` hits
    the real Postgres ``lessons`` table; we mock it module-level so unit
    tests don't need a DB. ``_gather_domain_leaderboards`` reads JSON
    files under ``data/research/`` — those don't exist in tmp_path so the
    fn returns "present: False" for every domain (handled gracefully).
    """

    def test_skip_llm_outputs_summary_json(self, tmp_path, monkeypatch, capsys):
        """--skip-llm path: never calls LLM, still emits the summary JSON line."""
        monkeypatch.chdir(tmp_path)
        with patch.object(digest_module, "_gather_recent_lessons", return_value=[]):
            rc = digest_module.main(["--skip-llm"])
        assert rc == 0
        out = capsys.readouterr().out.strip().splitlines()
        # Last line should be parseable JSON.
        summary = json.loads(out[-1])
        assert summary["skip_llm"] is True
        assert summary["n_patterns"] == 0
        assert summary["hypothesis_ticket_ids"] == []
        assert summary["provider"] == "none"

    def test_dry_run_with_mock_llm_does_not_write(self, tmp_path, monkeypatch, capsys):
        """--dry-run path: calls LLM but doesn't enqueue or persist."""
        monkeypatch.chdir(tmp_path)
        fake_response = json.dumps(
            {
                "summary": "dry test",
                "patterns": [{"domains": ["nfl", "weather"], "headline": "h"}],
                "hypotheses": [{"title": "fake", "domain": "nfl", "rationale": "r"}],
            }
        )
        with (
            patch.object(digest_module, "_gather_recent_lessons", return_value=[]),
            patch(
                "sibyl.learning.claude_print_invoker.call_llm",
                return_value=(fake_response, "claude"),
            ),
        ):
            rc = digest_module.main(["--dry-run"])
        assert rc == 0
        summary_line = capsys.readouterr().out.strip().splitlines()[-1]
        summary = json.loads(summary_line)
        assert summary["dry_run"] is True
        assert summary["n_patterns"] == 1
        # Dry-run records the parsed output but does not enqueue.
        assert "dry_run_parsed" in summary
        assert summary["hypothesis_ticket_ids"] == []


class TestEnqueueHypothesisTickets:
    def test_skips_unsupported_domain(self):
        parsed = {
            "hypotheses": [
                {"title": "valid one", "domain": "nfl", "rationale": "r"},
                {"title": "bad domain", "domain": "politics", "rationale": "r"},
                {"title": "no domain", "rationale": "r"},
            ]
        }
        # Mock the queue so we don't actually hit Postgres.
        with patch("sibyl.research.queue.ResearchQueue") as mock_q_cls:
            mock_q = mock_q_cls.return_value
            mock_q.enqueue.side_effect = [101, 102, 103]
            out = digest_module._enqueue_hypothesis_tickets(parsed, max_n=10)
        # Only the supported-domain entry enqueues.
        assert out == [101]
        assert mock_q.enqueue.call_count == 1

    def test_respects_max_n_cap(self):
        parsed = {
            "hypotheses": [{"title": f"h{i}", "domain": "nfl", "rationale": "r"} for i in range(5)]
        }
        with patch("sibyl.research.queue.ResearchQueue") as mock_q_cls:
            mock_q = mock_q_cls.return_value
            mock_q.enqueue.side_effect = [10, 20, 30, 40, 50]
            out = digest_module._enqueue_hypothesis_tickets(parsed, max_n=2)
        assert len(out) == 2
        assert mock_q.enqueue.call_count == 2

    def test_empty_hypotheses_returns_empty(self):
        with patch("sibyl.research.queue.ResearchQueue") as mock_q_cls:
            out = digest_module._enqueue_hypothesis_tickets({}, max_n=3)
        assert out == []
        # Queue not even instantiated when no work to do.
        mock_q_cls.assert_not_called()
