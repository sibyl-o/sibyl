"""Tests for voice_intake — claude transcribe+classify → ticket dispatch."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.research.voice_intake import _extract_json, intake_voice


@pytest.fixture
def audio_file(tmp_path: Path) -> Path:
    p = tmp_path / "voice-note.m4a"
    p.write_bytes(b"fake audio bytes")
    return p


def _mock_subprocess_returning(claude_json: dict) -> MagicMock:
    """Build a subprocess.run mock that returns claude_json as stdout."""
    runner = MagicMock()
    result = MagicMock()
    result.stdout = json.dumps(claude_json)
    result.stderr = ""
    runner.return_value = result
    return runner


# ---- _extract_json --------------------------------------------------


class TestExtractJson:
    def test_direct_parse(self) -> None:
        assert _extract_json('{"x": 1}') == {"x": 1}

    def test_strips_code_fences(self) -> None:
        assert _extract_json('```json\n{"x": 1}\n```') == {"x": 1}

    def test_extracts_first_object(self) -> None:
        assert _extract_json('blah {"x": 1} blah') == {"x": 1}

    def test_returns_none_on_garbage(self) -> None:
        assert _extract_json("not json") is None


# ---- voice intake — happy paths -----------------------------------


class TestVoiceIntakeClassifications:
    def test_hypothesis_drops_hypothesis_ticket(self, audio_file: Path, tmp_path: Path) -> None:
        runner = _mock_subprocess_returning(
            {
                "transcription": "I want to test sparsity in cross-sectional models.",
                "classification": "hypothesis",
                "relevant_module": None,
                "summary": "test sparsity factor in cross-section",
            }
        )
        queue = MagicMock()
        queue.enqueue.return_value = 99
        outcome = intake_voice(
            audio_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["status"] == "ok"
        assert outcome["classification"] == "hypothesis"
        assert outcome["ticket_id"] == 99
        assert outcome["ticket_kind"] == "HYPOTHESIS"
        queue.enqueue.assert_called_once()
        kind, payload = queue.enqueue.call_args[0]
        assert kind == "HYPOTHESIS"
        assert "sparsity" in payload["transcription"]

    def test_audit_drops_audit_ticket_with_module(self, audio_file: Path, tmp_path: Path) -> None:
        runner = _mock_subprocess_returning(
            {
                "transcription": "I think the festina autofit might leak future returns",
                "classification": "audit",
                "relevant_module": "src/sibyl/trading/festina/",
                "summary": "festina autofit may leak forward returns",
            }
        )
        queue = MagicMock()
        queue.enqueue.return_value = 100
        outcome = intake_voice(
            audio_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["classification"] == "audit"
        assert outcome["audit_target"] == "src/sibyl/trading/festina/"
        kind, payload = queue.enqueue.call_args[0]
        assert kind == "AUDIT"
        assert payload["path"] == "src/sibyl/trading/festina/"

    def test_audit_without_module_defaults_to_root(self, audio_file: Path, tmp_path: Path) -> None:
        runner = _mock_subprocess_returning(
            {
                "transcription": "There is something fishy somewhere",
                "classification": "audit",
                "relevant_module": None,
                "summary": "vague audit concern",
            }
        )
        queue = MagicMock()
        queue.enqueue.return_value = 1
        outcome = intake_voice(
            audio_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["audit_target"] == "src/sibyl/"

    def test_observation_saves_note_no_ticket(self, audio_file: Path, tmp_path: Path) -> None:
        runner = _mock_subprocess_returning(
            {
                "transcription": "Markets feel choppy today",
                "classification": "observation",
                "relevant_module": None,
                "summary": "qualitative regime observation",
            }
        )
        queue = MagicMock()
        outcome = intake_voice(
            audio_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["classification"] == "observation"
        assert outcome["ticket_id"] is None
        queue.enqueue.assert_not_called()
        # Note must still be on disk
        assert Path(outcome["note_path"]).exists()
        assert "Markets feel choppy" in Path(outcome["note_path"]).read_text()

    def test_unknown_classification_falls_back_to_other(
        self, audio_file: Path, tmp_path: Path
    ) -> None:
        runner = _mock_subprocess_returning(
            {
                "transcription": "some text",
                "classification": "WEIRD_VALUE",
                "summary": "fallback test",
            }
        )
        queue = MagicMock()
        outcome = intake_voice(
            audio_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["classification"] == "other"
        assert outcome["ticket_id"] is None


# ---- voice intake — error paths -----------------------------------


class TestVoiceIntakeErrors:
    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            intake_voice(
                tmp_path / "nope.m4a",
                queue=MagicMock(),
                run_subprocess=MagicMock(),
            )

    def test_claude_timeout(self, audio_file: Path, tmp_path: Path) -> None:
        import subprocess as sp

        runner = MagicMock()
        runner.side_effect = sp.TimeoutExpired(cmd=["claude"], timeout=300)
        outcome = intake_voice(
            audio_file,
            output_dir=tmp_path / "notes",
            queue=MagicMock(),
            run_subprocess=runner,
        )
        assert outcome["status"] == "error"
        assert outcome["error"] == "claude_timeout"

    def test_claude_nonzero_exit(self, audio_file: Path, tmp_path: Path) -> None:
        import subprocess as sp

        runner = MagicMock()
        runner.side_effect = sp.CalledProcessError(returncode=1, cmd=["claude"], stderr="bang")
        outcome = intake_voice(
            audio_file,
            output_dir=tmp_path / "notes",
            queue=MagicMock(),
            run_subprocess=runner,
        )
        assert outcome["status"] == "error"
        assert outcome["error"] == "claude_exit_1"

    def test_garbage_json_returns_error(self, audio_file: Path, tmp_path: Path) -> None:
        runner = MagicMock()
        result = MagicMock()
        result.stdout = "not parseable garbage"
        result.stderr = ""
        runner.return_value = result
        outcome = intake_voice(
            audio_file,
            output_dir=tmp_path / "notes",
            queue=MagicMock(),
            run_subprocess=runner,
        )
        assert outcome["status"] == "error"
        assert outcome["error"] == "invalid_json"
