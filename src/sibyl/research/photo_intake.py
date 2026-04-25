"""Photo OCR intake — extract content from a photo + drop research note.

Operator photographs a paper printout, whiteboard, chart, or screen.
OpenClaw downloads the image to NucBox and shells out:

    sibyl research intake photo /tmp/photo-abc.jpg

Claude OCRs + extracts (a) source citation if visible, (b) key claims,
(c) any factor formulas. If the photo is a paper title page or abstract
with a clear citation, drops a HYPOTHESIS ticket pointing at the cited
work. Otherwise just saves the extracted markdown for human review.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

INTAKE_PROMPT = """You are processing a photograph from a quant trading operator.
The photo may be: a paper printout, whiteboard, chart, screenshot, or page of notes.

(1) OCR the readable text. Be literal; do NOT paraphrase.

(2) Identify whether this is:
  - paper          → academic paper title page, abstract, conclusion section,
                     or page with a clear citation/DOI/arxiv id
  - chart          → price/return chart, factor performance plot, etc.
  - whiteboard     → handwritten notes, formulas, diagrams
  - screenshot     → terminal/dashboard/code screenshot
  - other          → anything else

(3) Extract any of the following IF VISIBLE:
  - paper_citation:  full citation if this is a paper page (None otherwise)
  - arxiv_id:        e.g. "2502.16789" if visible
  - paper_url:       URL if printed on the page
  - key_claims:      list of claims/findings the photo conveys (≤5 items)
  - formulas:        list of factor/feature/algorithm formulas (≤5 items)

Output a single JSON object on stdout, no other text:
{
  "ocr_text": "<verbatim>",
  "kind": "paper|chart|whiteboard|screenshot|other",
  "paper_citation": "<text or null>",
  "arxiv_id": "<id or null>",
  "paper_url": "<url or null>",
  "key_claims": [...],
  "formulas": [...],
  "summary": "<≤200 chars>"
}
"""


def intake_photo(
    image_path: Path | str,
    *,
    output_dir: Path | str = "data/research/photo_notes",
    claude_cmd: str = "claude",
    queue: Any | None = None,
    run_subprocess: Any = subprocess.run,
) -> dict[str, Any]:
    """Process one photo end-to-end. Returns the outcome dict."""
    image_path = Path(image_path)
    if not image_path.exists():
        raise FileNotFoundError(f"image file not found: {image_path}")

    cmd = [
        claude_cmd,
        "--print",
        "--add-dir",
        str(image_path.parent),
        f"{INTAKE_PROMPT}\n\nImage file: {image_path.name}",
    ]
    logger.info("photo-intake: invoking claude on %s", image_path)
    try:
        result = run_subprocess(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
        raw_output = result.stdout
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "claude_timeout"}
    except subprocess.CalledProcessError as e:
        return {
            "status": "error",
            "error": f"claude_exit_{e.returncode}",
            "stderr": e.stderr[:500],
        }

    parsed = _extract_json(raw_output)
    if parsed is None:
        return {
            "status": "error",
            "error": "invalid_json",
            "raw_first_500": raw_output[:500],
        }

    ocr_text = (parsed.get("ocr_text") or "").strip()
    kind = (parsed.get("kind") or "other").lower()
    summary = (parsed.get("summary") or "").strip()
    arxiv_id = parsed.get("arxiv_id")
    paper_url = parsed.get("paper_url")
    paper_citation = parsed.get("paper_citation")
    key_claims = parsed.get("key_claims") or []
    formulas = parsed.get("formulas") or []

    # Always save the extraction markdown for human review.
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    note_path = output_dir / f"{datetime.now(UTC).strftime('%Y-%m-%dT%H%M%S')}-{kind}.md"
    sections: list[str] = [
        f"# Photo intake ({kind})",
        "",
        f"**Source**: `{image_path}`",
        f"**Captured**: {datetime.now(UTC).isoformat()}",
        f"**Summary**: {summary}",
    ]
    if paper_citation:
        sections.append(f"**Citation**: {paper_citation}")
    if arxiv_id:
        sections.append(f"**arxiv_id**: {arxiv_id}")
    if paper_url:
        sections.append(f"**URL**: {paper_url}")
    sections.append("")
    if key_claims:
        sections.append("## Key claims\n")
        for c in key_claims:
            sections.append(f"- {c}")
        sections.append("")
    if formulas:
        sections.append("## Formulas\n")
        for f in formulas:
            sections.append(f"- `{f}`")
        sections.append("")
    sections.append("## OCR text\n")
    sections.append(ocr_text)
    note_path.write_text("\n".join(sections))

    outcome: dict[str, Any] = {
        "status": "ok",
        "kind": kind,
        "summary": summary,
        "note_path": str(note_path),
        "ticket_id": None,
    }

    # If this is a paper with a clear citation, drop a HYPOTHESIS ticket.
    if kind == "paper" and (paper_url or arxiv_id):
        if queue is None:
            from sibyl.research.queue import ResearchQueue

            queue = ResearchQueue()
        ticket_id = queue.enqueue(
            "HYPOTHESIS",
            {
                "source": "photo_intake",
                "title": summary[:120] or paper_citation or "photo-intake paper",
                "paper_url": paper_url or "",
                "arxiv_id": arxiv_id or "",
                "citation": paper_citation or "",
                "note_path": str(note_path),
            },
            priority=4,
        )
        outcome["ticket_id"] = ticket_id
        outcome["ticket_kind"] = "HYPOTHESIS"

    logger.info(
        "photo-intake: kind=%s ticket_id=%s note=%s",
        kind,
        outcome["ticket_id"],
        note_path,
    )
    return outcome


def _extract_json(raw: str) -> dict[str, Any] | None:
    raw = raw.strip()
    try:
        result = json.loads(raw)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            result = json.loads(match.group(0))
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass
    stripped = re.sub(r"^```(?:json)?\s*\n", "", raw, flags=re.MULTILINE)
    stripped = re.sub(r"\n```\s*$", "", stripped, flags=re.MULTILINE)
    try:
        result = json.loads(stripped)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        return None
    return None
