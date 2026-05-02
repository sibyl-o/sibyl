#!/usr/bin/env python3
"""Weekly synthesizer — turn raw lessons into invariants + open questions.

Reads the last 7 days of ``lessons`` table rows (across all sources +
kinds) plus tournament leaderboard + audit_trail context, asks
``claude --print`` to identify recurring patterns, and writes:

1. One ``kind='synthesis'`` lesson row summarizing the week's themes.
2. Up to N ``HYPOTHESIS`` tickets in ``research_queue`` for the most
   actionable patterns (so the next iteration's tournament has fresh
   challengers to score).

This is the "loop becomes a flywheel" moment — each week's lessons
inform the next week's hypotheses, which become tournament challengers,
which become auto-promotions, which feed back as production
performance, which produce more lessons. Cron-driven, zero operator
involvement.

Usage:
    sibyl-weekly-lessons-synthesis           # synthesize + auto-enqueue
    sibyl-weekly-lessons-synthesis --dry-run # print plan, don't write
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("weekly_lessons_synthesis")

# Cap how many HYPOTHESIS tickets one synthesis pass can spawn.
# Prevents a single Claude rant from flooding the tournament queue.
MAX_HYPOTHESES_PER_SYNTHESIS = 5

# Window of lessons to feed claude. 7d × ~10 rows/day = ~70 rows worst
# case, plenty of context for the synthesizer.
SYNTHESIS_WINDOW_DAYS = 7


def _gather_lessons(days: int) -> list[dict[str, Any]]:
    """Pull the last ``days`` of lessons via LessonsStore."""
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    lessons = store.list_recent(days=days, limit=500)
    return [lesson.to_dict() for lesson in lessons]


def _gather_tournament_state() -> dict[str, Any]:
    """Snapshot of the tournament leaderboard for context."""
    from pathlib import Path

    path = Path("data/research/tournament_leaderboard.json")
    if not path.is_file():
        return {"present": False}
    try:
        data = json.loads(path.read_text())
        return {"present": True, "entries": data}
    except Exception:  # noqa: BLE001
        return {"present": False, "error": "failed to parse"}


def _build_synthesis_prompt(
    lessons: list[dict[str, Any]],
    tournament: dict[str, Any],
    *,
    max_hypotheses: int,
) -> str:
    """Assemble the prompt fed to claude --print."""
    return f"""You are the Sibyl trading system's weekly synthesizer.

Below is the last {SYNTHESIS_WINDOW_DAYS} days of structured lessons from
both Mac-side Claude Code sessions and gmk-side claude-routines, plus the
current tournament leaderboard. Your job: identify recurring patterns,
distill invariants worth remembering, and propose concrete HYPOTHESIS
tickets to test in the next tournament round.

OUTPUT FORMAT (return EXACTLY this JSON shape, no prose):

```json
{{
  "summary": "one-line headline of the week's biggest theme (≤120 chars)",
  "patterns": [
    {{
      "kind": "pattern|invariant|open_question",
      "headline": "short title",
      "evidence": ["lesson_id 42", "lesson_id 57", ...],
      "detail": "1-3 sentence explanation"
    }}
  ],
  "hypotheses": [
    {{
      "title": "short challenger spec name (kebab-case)",
      "rationale": "why this might work",
      "domain": "equities|crypto|infra|meta",
      "feature_additions": [
        // Either a bare name (must already exist in FeatureStore):
        "existing_feature_name",
        // OR a DSL-formula object — preferred when proposing a new
        // feature, because the materializer will validate + register
        // it as a candidate before the tournament round runs.
        {{
          "name": "snake_case_new_feature",
          "formula": "ratio(volume_30d, volume_90d) * sign(close_return_5d)"
        }}
      ],
      "feature_subset": null
    }}
  ]
}}
```

Allowed DSL operators:  + - * / < <= > >= == and or not (and unary -)
Allowed DSL functions:  ratio(a,b)  sign(a)  log(a)  abs(a)
                         clip(a,lo,hi)  rolling_mean(col,window)
                         rolling_std(col,window)  pct_change(col,n)
                         z_score(col,window)
Identifiers must be DataFrame columns or numeric literals.

Hard limits:
- Max {max_hypotheses} hypotheses per pass (the tournament has finite slots)
- Each `feature_additions` list ≤ 5 items
- Cite lesson_ids as integers; only reference IDs that actually appear in
  the lessons input below
- Prefer formula-form entries when proposing a *new* feature — bare-name
  entries assume the feature already exists and will be silently dropped
  if not.
- If nothing notable happened this week, return an empty patterns +
  hypotheses array with a summary like "quiet week, no new themes"

LESSONS ({len(lessons)} rows, last {SYNTHESIS_WINDOW_DAYS}d):
```json
{json.dumps(lessons, default=str, indent=2)[:30000]}
```

TOURNAMENT STATE:
```json
{json.dumps(tournament, default=str, indent=2)[:5000]}
```

Return ONLY the JSON, no markdown fences, no commentary."""


def _resolve_claude_bin() -> str:
    """Locate the ``claude`` binary — defense-in-depth against systemd
    PATH quirks.

    Lookup order:
    1. SIBYL_CLAUDE_CLI_BIN env override (matches sibyl-supervisor-digest
       unit's existing convention)
    2. /home/sibyl/.local/bin/claude (the pinned install location on gmk
       per the operator's deploy)
    3. shutil.which("claude") fallback for dev machines
    4. bare "claude" as last-resort (will fail loudly via FileNotFoundError
       which the caller handles)
    """
    import shutil

    override = os.environ.get("SIBYL_CLAUDE_CLI_BIN")
    if override and Path(override).is_file():
        return override
    pinned = "/home/sibyl/.local/bin/claude"
    if Path(pinned).is_file():
        return pinned
    found = shutil.which("claude")
    if found:
        return found
    return "claude"


def _call_claude(prompt: str, *, timeout_s: int = 600) -> str | None:
    """Invoke ``claude --print`` with the synthesis prompt. Returns stdout."""
    bin_path = _resolve_claude_bin()
    try:
        result = subprocess.run(
            [bin_path, "--print"],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("claude --print unavailable (bin=%s): %s", bin_path, exc)
        return None
    if result.returncode != 0:
        logger.warning(
            "claude --print exited %d (bin=%s): %s",
            result.returncode,
            bin_path,
            (result.stderr or "")[:200],
        )
        return None
    return result.stdout


def _parse_synthesis(raw: str) -> dict[str, Any] | None:
    """Extract the JSON payload from claude's response.

    Tolerates code-fence wrapping (```json ... ```) since claude
    occasionally re-wraps despite the prompt asking otherwise.
    """
    text = raw.strip()
    # Strip code fences
    for fence in ("```json", "```"):
        if text.startswith(fence):
            text = text[len(fence) :].lstrip()
            if text.endswith("```"):
                text = text[:-3].rstrip()
            break
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("synthesis JSON parse failed: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    return data


def _write_synthesis_lesson(
    parsed: dict[str, Any],
    *,
    source_lesson_ids: list[int],
) -> int | None:
    """Persist the synthesis as one lesson row + supersede source rows."""
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    summary = (parsed.get("summary") or "weekly synthesis").strip()
    patterns = parsed.get("patterns") or []
    hypotheses = parsed.get("hypotheses") or []

    try:
        synth_id = store.write(
            source="auto:weekly_synthesizer",
            kind="synthesis",
            summary=summary[:120],
            detail={
                "patterns": patterns,
                "hypotheses": hypotheses,
                "n_source_lessons": len(source_lesson_ids),
                "synthesized_at": datetime.now(UTC).isoformat(),
            },
            domain="meta",
            links={"source_lesson_ids": source_lesson_ids[:200]},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("synthesis lesson write failed: %s", exc)
        return None

    # Don't supersede source rows automatically — they remain queryable
    # in their own right. The link is one-way: synthesis points at
    # sources via links.source_lesson_ids; sources don't get marked
    # superseded_by until they're truly subsumed (manual operator step).

    return int(synth_id)


def _enqueue_hypotheses(
    parsed: dict[str, Any],
    *,
    synth_lesson_id: int | None,
    max_n: int = MAX_HYPOTHESES_PER_SYNTHESIS,
    dry_run: bool = False,
) -> list[int]:
    """Drop HYPOTHESIS tickets for each candidate. Returns ticket_ids."""
    hypotheses = parsed.get("hypotheses") or []
    if not isinstance(hypotheses, list):
        return []
    hypotheses = hypotheses[:max_n]
    if dry_run:
        for h in hypotheses:
            title = h.get("title", "(untitled)")
            print(f"  [dry-run] would enqueue HYPOTHESIS: {title}")
        return []

    from sibyl.research.queue import ResearchQueue

    queue = ResearchQueue()
    enqueued: list[int] = []
    for h in hypotheses:
        if not isinstance(h, dict):
            continue
        title = (h.get("title") or "").strip()
        if not title:
            continue
        payload = {
            "origin": "weekly_synthesis",
            "title": title,
            "rationale": h.get("rationale", ""),
            "domain": h.get("domain", "meta"),
            "feature_additions": h.get("feature_additions") or [],
            "feature_subset": h.get("feature_subset"),
            "source_synthesis_lesson_id": synth_lesson_id,
        }
        try:
            ticket_id = int(queue.enqueue("HYPOTHESIS", payload))
            enqueued.append(ticket_id)
            logger.info(
                "enqueued HYPOTHESIS ticket %d from synthesis: %s",
                ticket_id,
                title,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("failed to enqueue hypothesis %r: %s", title, exc)
    return enqueued


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan without writing the lesson row or enqueuing tickets",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=SYNTHESIS_WINDOW_DAYS,
        help=f"Lookback window (default {SYNTHESIS_WINDOW_DAYS})",
    )
    parser.add_argument(
        "--max-hypotheses",
        type=int,
        default=MAX_HYPOTHESES_PER_SYNTHESIS,
        help="Cap on hypothesis tickets to enqueue",
    )
    parser.add_argument(
        "--no-claude",
        action="store_true",
        help=(
            "Skip the claude --print step; useful for testing the rest of the "
            "pipeline without consuming a turn"
        ),
    )
    parser.add_argument(
        "--inject-synthesis-json",
        type=str,
        default=None,
        help="Path to a pre-built synthesis JSON file; overrides claude. For tests.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    print(f"[synthesis] gathering lessons from last {args.days}d...")
    lessons = _gather_lessons(args.days)
    print(f"[synthesis] found {len(lessons)} rows")
    if not lessons and not args.inject_synthesis_json:
        print("[synthesis] nothing to synthesize this week; skipping")
        return 0

    tournament = _gather_tournament_state()

    # Get the synthesis JSON: from injection path (tests), from claude,
    # or skip.
    parsed: dict[str, Any] | None = None
    if args.inject_synthesis_json:
        from pathlib import Path

        try:
            parsed = json.loads(Path(args.inject_synthesis_json).read_text())
        except Exception as exc:  # noqa: BLE001
            print(f"[synthesis] inject path read failed: {exc}", file=sys.stderr)
            return 1
    elif args.no_claude:
        print("[synthesis] --no-claude set; skipping claude call")
        return 0
    else:
        prompt = _build_synthesis_prompt(
            lessons,
            tournament,
            max_hypotheses=args.max_hypotheses,
        )
        print(f"[synthesis] calling claude --print ({len(prompt)} chars)...")
        raw = _call_claude(prompt)
        if raw is None:
            print("[synthesis] claude unavailable; aborting", file=sys.stderr)
            return 1
        parsed = _parse_synthesis(raw)
        if parsed is None:
            print("[synthesis] claude output not valid JSON; aborting", file=sys.stderr)
            return 1

    summary = parsed.get("summary", "(no summary)")
    n_patterns = len(parsed.get("patterns") or [])
    n_hypotheses = len(parsed.get("hypotheses") or [])
    print(f"[synthesis] '{summary}'")
    print(f"[synthesis] {n_patterns} patterns, {n_hypotheses} hypotheses")

    source_ids = [int(lesson["id"]) for lesson in lessons if "id" in lesson]

    if args.dry_run:
        print("[synthesis] --dry-run set; not writing lesson or enqueuing")
        _enqueue_hypotheses(
            parsed,
            synth_lesson_id=None,
            max_n=args.max_hypotheses,
            dry_run=True,
        )
        return 0

    synth_id = _write_synthesis_lesson(parsed, source_lesson_ids=source_ids)
    if synth_id is not None:
        print(f"[synthesis] wrote lesson_id={synth_id}")

    ticket_ids = _enqueue_hypotheses(
        parsed,
        synth_lesson_id=synth_id,
        max_n=args.max_hypotheses,
    )
    if ticket_ids:
        print(f"[synthesis] enqueued HYPOTHESIS tickets: {ticket_ids}")

    # JSON last line for cron / test consumers
    print(
        json.dumps(
            {
                "synthesis_lesson_id": synth_id,
                "hypothesis_ticket_ids": ticket_ids,
                "n_patterns": n_patterns,
                "n_source_lessons": len(source_ids),
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
