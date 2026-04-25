"""Tests for photo_intake — claude OCR + paper-detection."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.research.photo_intake import intake_photo


@pytest.fixture
def image_file(tmp_path: Path) -> Path:
    p = tmp_path / "photo.jpg"
    p.write_bytes(b"fake jpeg bytes")
    return p


def _mock_subprocess(claude_json: dict) -> MagicMock:
    runner = MagicMock()
    result = MagicMock()
    result.stdout = json.dumps(claude_json)
    result.stderr = ""
    runner.return_value = result
    return runner


class TestPhotoIntake:
    def test_paper_with_arxiv_id_drops_hypothesis_ticket(
        self, image_file: Path, tmp_path: Path
    ) -> None:
        runner = _mock_subprocess(
            {
                "ocr_text": "AlphaAgent: LLM-Driven Alpha Mining",
                "kind": "paper",
                "paper_citation": "AlphaAgent (arXiv 2502.16789, 2025)",
                "arxiv_id": "2502.16789",
                "paper_url": "https://arxiv.org/abs/2502.16789",
                "key_claims": ["11.0% annual excess return on CSI 500"],
                "formulas": [],
                "summary": "AlphaAgent paper page",
            }
        )
        queue = MagicMock()
        queue.enqueue.return_value = 200
        outcome = intake_photo(
            image_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["status"] == "ok"
        assert outcome["kind"] == "paper"
        assert outcome["ticket_id"] == 200
        assert outcome["ticket_kind"] == "HYPOTHESIS"
        kind, payload = queue.enqueue.call_args[0]
        assert kind == "HYPOTHESIS"
        assert payload["arxiv_id"] == "2502.16789"
        assert payload["paper_url"].startswith("https://arxiv.org/")

    def test_paper_without_url_or_arxiv_skips_ticket(
        self, image_file: Path, tmp_path: Path
    ) -> None:
        """A paper-classified photo with no machine-readable identifier should
        save the note but not create a ticket — the operator can review later."""
        runner = _mock_subprocess(
            {
                "ocr_text": "Some paper-looking text",
                "kind": "paper",
                "paper_citation": None,
                "arxiv_id": None,
                "paper_url": None,
                "key_claims": ["claim 1"],
                "formulas": [],
                "summary": "ambiguous paper page",
            }
        )
        queue = MagicMock()
        outcome = intake_photo(
            image_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["status"] == "ok"
        assert outcome["ticket_id"] is None
        queue.enqueue.assert_not_called()
        assert Path(outcome["note_path"]).exists()

    def test_chart_only_saves_note(self, image_file: Path, tmp_path: Path) -> None:
        runner = _mock_subprocess(
            {
                "ocr_text": "SPY 1Y chart",
                "kind": "chart",
                "key_claims": ["SPY up 12% YTD"],
                "summary": "SPY chart",
            }
        )
        queue = MagicMock()
        outcome = intake_photo(
            image_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["kind"] == "chart"
        assert outcome["ticket_id"] is None
        queue.enqueue.assert_not_called()

    def test_whiteboard_with_formulas_saves_note(self, image_file: Path, tmp_path: Path) -> None:
        runner = _mock_subprocess(
            {
                "ocr_text": "IC = corr(score, return)",
                "kind": "whiteboard",
                "formulas": ["IC = corr(score, return)"],
                "summary": "IC formula on whiteboard",
            }
        )
        queue = MagicMock()
        outcome = intake_photo(
            image_file,
            output_dir=tmp_path / "notes",
            queue=queue,
            run_subprocess=runner,
        )
        assert outcome["kind"] == "whiteboard"
        note = Path(outcome["note_path"]).read_text()
        assert "IC = corr(score, return)" in note

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            intake_photo(tmp_path / "nope.jpg", queue=MagicMock(), run_subprocess=MagicMock())

    def test_claude_timeout(self, image_file: Path, tmp_path: Path) -> None:
        import subprocess as sp

        runner = MagicMock()
        runner.side_effect = sp.TimeoutExpired(cmd=["claude"], timeout=300)
        outcome = intake_photo(
            image_file,
            output_dir=tmp_path / "notes",
            queue=MagicMock(),
            run_subprocess=runner,
        )
        assert outcome["status"] == "error"
