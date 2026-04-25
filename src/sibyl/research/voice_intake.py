"""Voice intake — transcribe + classify + drop appropriate research_queue ticket.

Operator records a voice note in Telegram. OpenClaw downloads the
audio file to NucBox and shells out:

    sibyl research intake voice /tmp/voice-note-abc.m4a

This module reads the file, uses ``claude --print`` to transcribe AND
classify in one call (cheaper than two), then dispatches based on
classification:

    classification=hypothesis  → research_queue HYPOTHESIS ticket
    classification=audit       → research_queue AUDIT ticket
                                 (scoped to relevant_module if claude
                                 identified one, else src/sibyl/)
    classification=observation → save to data/research/voice_notes/
    classification=other       → save to data/research/voice_notes/

The transcription is always saved to ``data/research/voice_notes/`` for
cold-storage audit. Only the *interpretation* (ticket vs. note) varies
by classification.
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

VALID_CLASSIFICATIONS = frozenset({"hypothesis", "audit", "observation", "other"})

INTAKE_PROMPT = """You are processing a voice note from a quant trading operator.

(1) TRANSCRIBE the audio attachment to plain text. Be literal — do NOT
correct grammar or paraphrase.

(2) CLASSIFY the intent into exactly one of these:
  - hypothesis  → operator wants to test a new factor/feature/strategy idea,
                  or wants to read a paper they heard about
  - audit       → operator noticed a possible bug, leakage, or risk in the
                  Sibyl codebase
  - observation → operator wants to log a market observation, regime
                  change, or qualitative note for later review
  - other       → casual remark, unclear intent

(3) For the audit classification ONLY, identify the relevant Sibyl
module path (e.g., "src/sibyl/risk/", "src/sibyl/domains/equities/").
Use null if you can't tell.

(4) Write a short SUMMARY (≤200 chars) capturing the operator's intent.

Output a single JSON object on stdout, no other text:
{
  "transcription": "<verbatim>",
  "classification": "hypothesis|audit|observation|other",
  "relevant_module": "<repo-relative path or null>",
  "summary": "<≤200 chars>"
}
"""


def intake_voice(
    audio_path: Path | str,
    *,
    output_dir: Path | str = "data/research/voice_notes",
    claude_cmd: str = "claude",
    chat_actions: Any | None = None,
    queue: Any | None = None,
    run_subprocess: Any = subprocess.run,
) -> dict[str, Any]:
    """Process one voice note end-to-end. Returns the outcome dict.

    The transcription + classification + any spawned ticket id all go in
    the returned dict so the caller (OpenClaw) can post a status reply.
    """
    audio_path = Path(audio_path)
    if not audio_path.exists():
        raise FileNotFoundError(f"audio file not found: {audio_path}")

    # 1. Transcribe + classify via claude --print with audio attachment.
    cmd = [
        claude_cmd,
        "--print",
        "--add-dir",
        str(audio_path.parent),
        f"{INTAKE_PROMPT}\n\nAudio file: {audio_path.name}",
    ]
    logger.info("voice-intake: invoking claude on %s", audio_path)
    try:
        result = run_subprocess(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
        raw_output = result.stdout
    except subprocess.TimeoutExpired as e:
        logger.error("voice-intake: claude timed out: %s", e)
        return {"status": "error", "error": "claude_timeout"}
    except subprocess.CalledProcessError as e:
        logger.error("voice-intake: claude exited %s: %s", e.returncode, e.stderr[:500])
        return {"status": "error", "error": f"claude_exit_{e.returncode}", "stderr": e.stderr[:500]}

    # 2. Parse JSON from claude output (defensive — claude sometimes wraps).
    parsed = _extract_json(raw_output)
    if parsed is None:
        logger.error("voice-intake: could not parse JSON from claude output")
        return {
            "status": "error",
            "error": "invalid_json",
            "raw_first_500": raw_output[:500],
        }

    transcription = (parsed.get("transcription") or "").strip()
    classification = (parsed.get("classification") or "other").lower()
    if classification not in VALID_CLASSIFICATIONS:
        logger.warning(
            "voice-intake: unknown classification %r → falling back to other", classification
        )
        classification = "other"
    summary = (parsed.get("summary") or "").strip()
    relevant_module = parsed.get("relevant_module")

    # 3. Always save transcription to disk for cold-storage audit.
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    note_path = output_dir / f"{datetime.now(UTC).strftime('%Y-%m-%dT%H%M%S')}-{classification}.md"
    note_path.write_text(
        f"# Voice note ({classification})\n\n"
        f"**Source**: `{audio_path}`\n"
        f"**Captured**: {datetime.now(UTC).isoformat()}\n"
        f"**Summary**: {summary}\n\n"
        f"## Transcription\n\n{transcription}\n"
    )

    outcome: dict[str, Any] = {
        "status": "ok",
        "classification": classification,
        "summary": summary,
        "note_path": str(note_path),
        "ticket_id": None,
    }

    # 4. Dispatch by classification.
    if queue is None:
        from sibyl.research.queue import ResearchQueue

        queue = ResearchQueue()

    if classification == "hypothesis":
        ticket_id = queue.enqueue(
            "HYPOTHESIS",
            {
                "source": "voice_intake",
                "summary": summary,
                "transcription": transcription[:5000],
                "note_path": str(note_path),
                "title": summary[:120] or "voice-note hypothesis",
            },
            priority=4,
        )
        outcome["ticket_id"] = ticket_id
        outcome["ticket_kind"] = "HYPOTHESIS"
    elif classification == "audit":
        target_path = relevant_module or "src/sibyl/"
        ticket_id = queue.enqueue(
            "AUDIT",
            {
                "source": "voice_intake",
                "path": target_path,
                "scope": "voice_observation",
                "summary": summary,
                "transcription": transcription[:5000],
                "note_path": str(note_path),
            },
            priority=5,
        )
        outcome["ticket_id"] = ticket_id
        outcome["ticket_kind"] = "AUDIT"
        outcome["audit_target"] = target_path
    # observation + other: just the note on disk, no ticket.

    logger.info(
        "voice-intake: classification=%s ticket_id=%s note=%s",
        classification,
        outcome["ticket_id"],
        note_path,
    )
    return outcome


def _extract_json(raw: str) -> dict[str, Any] | None:
    """Try to extract a JSON object from claude output. Tolerant of code fences."""
    # First try direct parse.
    raw = raw.strip()
    try:
        result = json.loads(raw)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    # Try to extract the first {...} balanced block.
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            result = json.loads(match.group(0))
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass

    # Strip markdown code fences and retry.
    stripped = re.sub(r"^```(?:json)?\s*\n", "", raw, flags=re.MULTILINE)
    stripped = re.sub(r"\n```\s*$", "", stripped, flags=re.MULTILINE)
    try:
        result = json.loads(stripped)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        return None

    return None
