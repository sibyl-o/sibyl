#!/usr/bin/env python3
"""Cross-domain tournament digest — find patterns spanning the 7 domains.

Reads each domain's tournament leaderboard + recent cross-domain lessons,
asks an LLM to identify patterns that *span* domains (e.g. "MLB drift
coincides with weather regime change", "FOMC week distorts equity factor
IR by N bp"), and emits up to ``MAX_HYPOTHESES`` cross-domain
HYPOTHESIS tickets back into ``research_queue``.

This is the missing complement to the weekly per-domain synthesizer
(``weekly_lessons_synthesis.py``), which reads lessons inside a single
domain silo. ADR-005 §6 — cross-domain reasoning is a first-class
autonomous routine.

Schedule (via ``deploy/claude-routines/22-cross-domain-tournament-digest.sh``
+ ``crontab.txt``): Sun 14:00 UTC, after the weekly synthesizer (12:00)
and the auto-deprecate sweep (13:00). Cost: 1 ``claude --print`` call/week.

Output: one structured JSON line on the LAST stdout line — the shell
wrapper reads it via ``tail -1 | jq`` and emits a routine_outcome
lesson with the counts.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("cross_domain_tournament_digest")

# Cap how many HYPOTHESIS tickets one digest pass can spawn. The
# weekly synthesizer already caps at 5; combining ours at 3 gives a
# total of 8/week which fits comfortably under the gmk Max-plan
# routine budget without flooding the tournament queue.
MAX_HYPOTHESES = 3

# Window for "recent cross-domain lessons" feed.
LESSONS_WINDOW_DAYS = 7

# Per-domain leaderboard files (per ``tournament.default_state_path``).
# Equities keeps the legacy bare path; the other 6 use the
# tournament_state_<domain>.json convention.
_DOMAIN_LEADERBOARD_PATHS: dict[str, Path] = {
    "equities": Path("data/research/tournament_state.json"),
    "crypto": Path("data/research/tournament_state_crypto.json"),
    "nfl": Path("data/research/tournament_state_nfl.json"),
    "mlb": Path("data/research/tournament_state_mlb.json"),
    "nhl": Path("data/research/tournament_state_nhl.json"),
    "weather": Path("data/research/tournament_state_weather.json"),
    "economics": Path("data/research/tournament_state_economics.json"),
}


def _gather_domain_leaderboards() -> dict[str, dict[str, Any]]:
    """Snapshot each domain's leaderboard for the LLM prompt.

    Returns a dict keyed by domain, each value containing either the
    parsed JSON state or ``{"present": False, "reason": "<...>"}`` so
    the LLM can see which domains are starved vs flowing.
    """
    out: dict[str, dict[str, Any]] = {}
    for domain, path in _DOMAIN_LEADERBOARD_PATHS.items():
        if not path.is_file():
            out[domain] = {"present": False, "reason": f"no state file at {path}"}
            continue
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            out[domain] = {"present": False, "reason": f"parse error: {exc}"}
            continue
        challengers = data.get("challengers", {})
        rounds = data.get("rounds", [])
        out[domain] = {
            "present": True,
            "n_challengers": len(challengers),
            "n_rounds": len(rounds),
            "last_updated": data.get("last_updated"),
            # Cap the included payload to keep the prompt bounded.
            "challengers": list(challengers.keys()),
            "recent_rounds": rounds[-10:] if rounds else [],
        }
    return out


def _gather_recent_lessons(days: int) -> list[dict[str, Any]]:
    """Pull the last ``days`` of lessons via LessonsStore.

    The cross-domain digest reads ALL kinds (not just synthesis) — a
    settlement-loss lesson on crypto plus a drift lesson on equities
    is exactly the kind of cross-domain pattern this routine looks for.
    """
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    lessons = store.list_recent(days=days, limit=300)
    return [lesson.to_dict() for lesson in lessons]


def _build_prompt(
    leaderboards: dict[str, dict[str, Any]],
    lessons: list[dict[str, Any]],
    *,
    max_hypotheses: int,
) -> str:
    """Assemble the cross-domain pattern-finding prompt."""
    return f"""You are Sibyl's cross-domain tournament digester.

Inputs below are (1) the snapshot of each domain's tournament leaderboard
and (2) the last {LESSONS_WINDOW_DAYS} days of structured lessons (from
both Mac-side Claude Code sessions and gmk-side claude-routines).

Your job is NOT to summarize per-domain activity — the weekly
synthesizer (routine 13) already does that. Your job is to find
patterns that SPAN domains. Examples of what to look for:

- "FOMC week distorts equity factor IR by N bp" — economics lesson + equities tournament drift round
- "MLB lessons cluster on rainy days" — MLB lessons + weather active contracts
- "Crypto drawdown coincides with risk-off macro print" — crypto + economics
- "NHL playoff cohort outperforms regular season" — NHL + cohort-level patterns
- "Weather contracts moneyline-arbitrage with crypto-funding" — exotic pairs

Patterns must be cross-domain (at least 2 distinct domain names) AND
actionable enough to test as a tournament ChallengerSpec.

OUTPUT FORMAT (return EXACTLY this JSON shape, no prose, no markdown):

```json
{{
  "summary": "one-line cross-domain theme of the week (<=120 chars)",
  "patterns": [
    {{
      "domains": ["domain_a", "domain_b"],
      "headline": "short title",
      "evidence": ["lesson_id 42", "leaderboard:equities row 3"],
      "hypothesis": "testable claim about the cross-domain interaction"
    }}
  ],
  "hypotheses": [
    {{
      "title": "short challenger name (<= 60 chars)",
      "domain": "primary domain for the new tournament challenger",
      "rationale": "1-2 sentences: why this challenger should exist",
      "feature_additions": ["feature_a", "feature_b"]
    }}
  ]
}}
```

Constraints:
- Max {max_hypotheses} entries in `hypotheses`.
- `domain` field MUST be one of: equities, crypto, nfl, mlb, nhl, weather, economics.
- If no genuine cross-domain pattern is visible, return empty `patterns` and
  `hypotheses` arrays — do NOT manufacture noise to fill the quota.

LEADERBOARDS:

```json
{json.dumps(leaderboards, default=str, indent=2)[:8000]}
```

LESSONS (last {LESSONS_WINDOW_DAYS} days):

```json
{json.dumps(lessons, default=str, indent=2)[:20000]}
```
"""


def _parse_digest_output(raw: str) -> dict[str, Any] | None:
    """Extract the JSON payload from the LLM output.

    LLMs sometimes wrap the response in markdown fences; tolerate that.
    Returns ``None`` if no parseable JSON object is found.
    """
    text = raw.strip()
    # Strip a leading ```json or ``` fence
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline + 1 :]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Fallback: find the first {...} block heuristically
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            logger.warning("digest output had no parseable JSON object")
            return None
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            logger.warning("digest output JSON parse failed: %s", exc)
            return None

    if not isinstance(parsed, dict):
        logger.warning("digest output was not a JSON object")
        return None
    return parsed


def _write_digest_lesson(parsed: dict[str, Any], *, provider: str) -> int | None:
    """Persist the digest as a single lesson row.

    Returns the lesson row id (or None on failure / dry-run path).
    """
    from sibyl.learning.lessons import LessonsStore

    try:
        store = LessonsStore()
        return store.write(
            source="gmk:22-cross-domain-tournament-digest",
            kind="cross_domain_digest",
            domain="meta",
            summary=str(parsed.get("summary") or "cross-domain digest")[:160],
            detail=parsed,
            links={"provider": provider},
            confidence=None,
        )
    except Exception:  # noqa: BLE001
        logger.warning("failed to write digest lesson", exc_info=True)
        return None


def _enqueue_hypothesis_tickets(parsed: dict[str, Any], *, max_n: int) -> list[int]:
    """Enqueue up to ``max_n`` HYPOTHESIS tickets from the parsed digest.

    Returns the list of enqueued ticket ids. Soft-skips ticket entries
    with missing or unsupported domain values.
    """
    from sibyl.research.queue import ResearchQueue
    from sibyl.research.tournament_registry import SUPPORTED_DOMAINS

    hypos = (parsed.get("hypotheses") or [])[:max_n]
    if not hypos:
        return []

    queue = ResearchQueue()
    out: list[int] = []
    for entry in hypos:
        domain = str(entry.get("domain") or "").strip().lower()
        if domain not in SUPPORTED_DOMAINS:
            logger.warning("skipping hypothesis with unsupported domain %r", domain)
            continue
        title = str(entry.get("title") or "").strip()[:120]
        if not title:
            continue
        try:
            tid = queue.enqueue(
                kind="HYPOTHESIS",
                payload={
                    "title": title,
                    "domain": domain,
                    "rationale": str(entry.get("rationale") or "")[:1000],
                    "feature_additions": list(entry.get("feature_additions") or [])[:10],
                    "source": "cross_domain_digest",
                },
            )
            out.append(int(tid))
        except Exception:  # noqa: BLE001
            logger.warning("failed to enqueue hypothesis %r", title, exc_info=True)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build prompt + call LLM, but don't write the lesson or enqueue tickets.",
    )
    parser.add_argument(
        "--skip-llm",
        action="store_true",
        help="Skip the LLM call entirely (useful in CI / unit tests).",
    )
    parser.add_argument(
        "--max-hypotheses",
        type=int,
        default=MAX_HYPOTHESES,
        help=f"Max HYPOTHESIS tickets to enqueue (default: {MAX_HYPOTHESES}).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    started_at = datetime.now(UTC)

    leaderboards = _gather_domain_leaderboards()
    lessons = _gather_recent_lessons(LESSONS_WINDOW_DAYS)
    n_domains_seen = sum(1 for d in leaderboards.values() if d.get("present"))

    logger.info(
        "gathered: %d domains with leaderboard, %d lessons in %dd window",
        n_domains_seen,
        len(lessons),
        LESSONS_WINDOW_DAYS,
    )

    summary_block: dict[str, Any] = {
        "started_at": started_at.isoformat(),
        "dry_run": args.dry_run,
        "skip_llm": args.skip_llm,
        "n_domains_seen": n_domains_seen,
        "n_lessons": len(lessons),
        "n_patterns": 0,
        "hypothesis_ticket_ids": [],
        "digest_lesson_id": None,
        "provider": "none",
    }

    if args.skip_llm:
        print(json.dumps(summary_block))
        return 0

    from sibyl.learning.claude_print_invoker import call_llm

    prompt = _build_prompt(leaderboards, lessons, max_hypotheses=args.max_hypotheses)
    raw, provider = call_llm(prompt)
    summary_block["provider"] = provider

    if raw is None:
        logger.warning("digest: both claude and ollama failed; bailing soft")
        print(json.dumps(summary_block))
        return 0

    parsed = _parse_digest_output(raw)
    if parsed is None:
        print(json.dumps(summary_block))
        return 0

    summary_block["n_patterns"] = len(parsed.get("patterns") or [])

    if args.dry_run:
        summary_block["dry_run_parsed"] = parsed
        print(json.dumps(summary_block))
        return 0

    lesson_id = _write_digest_lesson(parsed, provider=provider)
    summary_block["digest_lesson_id"] = lesson_id

    ticket_ids = _enqueue_hypothesis_tickets(parsed, max_n=args.max_hypotheses)
    summary_block["hypothesis_ticket_ids"] = ticket_ids

    print(json.dumps(summary_block))
    return 0


if __name__ == "__main__":
    sys.exit(main())
