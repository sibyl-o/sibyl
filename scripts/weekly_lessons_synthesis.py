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

from sibyl.domains.equities.feature_catalog import parent_features, under_used_features
from sibyl.learning.synthesis_panel import (
    EXTENSION_INSTRUCTION,
    FINAL_HYPOTHESIS_CAP,
    MAX_FAILED_BLOCK_ROWS,
    LENS_OLLAMA_TEMPS,
    LENS_ORDER,
    Candidate,
    assemble_final,
    blind_labels,
    build_anti_list_block,
    build_judge_prompt,
    build_lens_prompt,
    cluster_candidates,
    evidence_maps,
    parse_judge_response,
    quorum_tier,
    rank_representatives,
    select_by_judge,
    select_representative,
    validate_leg_output,
)

logger = logging.getLogger("weekly_lessons_synthesis")

# Cap how many HYPOTHESIS tickets one synthesis pass can spawn.
# Prevents a single Claude rant from flooding the tournament queue.
MAX_HYPOTHESES_PER_SYNTHESIS = 5

# Window of lessons to feed claude. 7d × ~10 rows/day = ~70 rows worst
# case, plenty of context for the synthesizer.
SYNTHESIS_WINDOW_DAYS = 7


def _gather_lessons(days: int, kinds: list[str] | None = None) -> list[dict[str, Any]]:
    """Pull the last ``days`` of lessons via LessonsStore.

    ``kinds=None`` (the legacy/daily path) forwards NO kinds filter —
    byte-identical behavior, synthesis rows included. The panel path
    passes an explicit allowlist that excludes ``synthesis`` (the WS2-B
    echo-loop fix).
    """
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    if kinds is None:
        lessons = store.list_recent(days=days, limit=500)
    else:
        lessons = store.list_recent(days=days, limit=500, kinds=kinds)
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


def _gather_conditioning_eval() -> dict[str, Any]:
    """Snapshot of the lesson-conditioning A/B eval for the prompt.

    Phase 3.4 produces ConditioningReport with conditioned vs
    unconditioned cohort PnL + lift. Including it here lets the
    synthesizer reason about whether the existing lessons are actually
    moving the needle — and propose hypotheses that target the
    weak spots.

    If the eval table is empty (no settled trades yet, or attribution
    not wired into emit paths), returns ``{"present": False}`` so the
    prompt can skip the section.
    """
    try:
        from sibyl.learning.conditioning_eval import ConditioningEval
    except ImportError:  # noqa: BLE001
        return {"present": False, "error": "conditioning_eval module unavailable"}
    try:
        report = ConditioningEval().evaluate()
    except Exception as exc:  # noqa: BLE001
        return {"present": False, "error": f"eval failed: {exc}"}
    return {"present": True, "report": report.to_dict()}


def _gather_recent_synthesis_titles(days: int = 28) -> list[str]:
    """Hypothesis titles from recent synthesis rows (weekly AND daily) for
    the ALREADY-PROPOSED anti-list. Panel path only — never called from
    ``_gather_lessons``. Defensive: rows missing/malformed on
    ``detail.hypotheses`` are skipped, never fatal. ``list_recent`` returns
    newest-first; cap at MAX_ANTI_LIST_TITLES after extraction.
    """
    from sibyl.learning.lessons import LessonsStore
    from sibyl.learning.synthesis_panel import MAX_ANTI_LIST_TITLES

    store = LessonsStore()
    titles: list[str] = []
    try:
        rows = store.list_recent(kinds=["synthesis"], days=days, limit=200)
    except Exception as exc:  # noqa: BLE001 — anti-list is best-effort
        logger.warning("anti-list gather failed (%s); proceeding without", exc)
        return []
    for row in rows:
        detail = row.to_dict().get("detail")
        hyps = detail.get("hypotheses") if isinstance(detail, dict) else None
        if not isinstance(hyps, list):
            continue
        for h in hyps:
            if isinstance(h, dict) and h.get("title"):
                titles.append(str(h["title"]))
        if len(titles) >= MAX_ANTI_LIST_TITLES:
            break
    return titles[:MAX_ANTI_LIST_TITLES]


def _gather_failed_verdicts(
    domain: str | None = None,
) -> tuple[list[Any], dict[str, int]]:
    """TRIED-AND-FAILED evidence from ``research_verdicts`` for the panel prompt.

    Mirrors :func:`_gather_recent_synthesis_titles` exactly in shape and in
    failure policy: best-effort, never fatal. The synthesizer has run without
    this since it existed, so an unreachable archive must leave it working
    precisely as before rather than aborting a weekly run.

    The archive refuses the ambient pool under pytest, so the DB is resolved via
    a seam a test can replace (``_verdict_db``).
    """
    try:
        from sibyl.research.verdicts import recent_failures

        db = _verdict_db()
        if db is None:
            return [], {"rows": 0, "no_regime": 0, "distinct_subjects": 0}
        return recent_failures(db, domain=domain)
    except Exception as exc:  # noqa: BLE001 — failure evidence is best-effort
        logger.warning("failed-verdict gather failed (%s); proceeding without", exc)
        return [], {"rows": 0, "no_regime": 0, "distinct_subjects": 0}


def _verdict_db() -> Any:
    """DB handle for the verdict archive, or None. Replaceable seam for tests.

    Returns None under SIBYL_TEST_MODE. This is a READ, so the ambient pool's
    write guard would not fire — but a unit test has no business opening a real
    TCP connection, and without this every panel test paid a connection timeout
    before the fail-soft path swallowed it.
    """
    import os

    if os.environ.get("SIBYL_TEST_MODE") == "1":
        return None
    from sibyl.db import get_db

    return get_db()


def _provenance(detail: dict[str, Any], context_fingerprints: list[str]) -> dict[str, Any]:
    """Record WHICH archived failures were shown to the panel.

    Named for what it actually holds, after review. An earlier version called
    this ``source_verdict_ids`` and set ``proposal_origin="verdict_archive"``,
    both of which over-claimed:

    * the values are ``subject_fingerprint``s — hashes of a hypothesis
      DEFINITION — not verdict row ids. One fingerprint stands behind many
      verdicts, so anyone querying ``research_verdicts`` by these "ids" would
      get nothing, or every verdict for those subjects including PASSes.
    * they are what was PUT IN FRONT of the panel, not what demonstrably
      influenced any proposal. The synthesis also draws on lessons, the
      tournament state, and the conditioning eval. Claiming the archive as the
      proposal's ORIGIN asserts a causal link that was never measured.

    Recording what was presented is the honest, achievable bar; real
    proposal-level attribution would need the model to cite its evidence and is
    not worth the complexity for an advisory feed.

    Spec §6.1.1: the archive is NOT gate-contained — it changes which hypotheses
    are proposed, and therefore the tested population, even though no gate reads
    it. Recording the provenance is the mitigation: a research-derived proposal
    is identifiable downstream and still has to pre-register before evidence
    collection. Absent when the archive contributed nothing, so the stamp always
    means something.
    """
    if not context_fingerprints:
        return detail
    return {**detail, "context_subject_fingerprints": list(context_fingerprints)}


def _build_synthesis_prompt(
    lessons: list[dict[str, Any]],
    tournament: dict[str, Any],
    *,
    max_hypotheses: int,
    conditioning: dict[str, Any] | None = None,
) -> str:
    """Assemble the prompt fed to claude --print."""
    conditioning_block = conditioning if conditioning is not None else {"present": False}
    # Ground the prompt in the REAL equities feature catalog so the LLM proposes
    # COMPUTABLE features (drawn from existing extractor columns) instead of
    # hallucinated names / prose / formula-form additions that get dropped
    # downstream. Best-effort: if the catalog can't load, omit the block.
    try:
        _v7 = parent_features()
        _addable = under_used_features()
    except Exception as exc:  # noqa: BLE001 — prompt grounding is best-effort
        # Surface it: a persistently-broken catalog silently reverts the prompt to
        # the ungrounded form that causes hallucinated/prose additions.
        logger.warning("equities catalog grounding unavailable (%s) — prompt ungrounded", exc)
        _v7, _addable = [], []
    equities_catalog_block = ""
    if _v7 and _addable:
        equities_catalog_block = (
            "\nEQUITIES FEATURE CATALOG — for hypotheses with domain=equities you "
            "MUST draw feature_additions ONLY from the ADDABLE list and feature_subset "
            "ONLY from the V7 list below. Do NOT invent names, and for equities do NOT "
            "use formula-form objects (they are not wired for equities and get dropped).\n"
            f"- ADDABLE (feature_additions-eligible, {len(_addable)}): {', '.join(_addable)}\n"
            f"- V7 (feature_subset-eligible, {len(_v7)}): {', '.join(_v7)}\n"
        )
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
{equities_catalog_block}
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

CONDITIONING EVAL (lesson-conditioned vs unconditioned trade cohorts):
```json
{json.dumps(conditioning_block, default=str, indent=2)[:3000]}
```

When ``conditioning.report.has_data`` is true, use ``lift_cents`` /
``lift_win_rate`` as evidence: positive lift means lessons are helping,
negative means the synthesizer should propose hypotheses that *replace*
the underperformers. Cite the lift numbers in patterns/hypotheses.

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


def _claude_subprocess_env() -> dict[str, str]:
    """Build the env for the claude subprocess.

    CRITICAL: strip ANTHROPIC_API_KEY (and friends) from the inherited env.
    Claude Code's authentication priority is:
      ANTHROPIC_API_KEY env > .credentials.json (subscription session)

    If our /etc/sibyl/env exports ANTHROPIC_API_KEY (it does, for other
    consumers like LLMSignalCache), Claude Code routes invocations through
    the API instead of the operator's Max plan subscription. The result
    is "Credit balance is too low" errors even though the subscription is
    paid + active.

    By stripping these vars from the subprocess env, claude falls back to
    its on-disk session credentials (~/.claude/.credentials.json) and
    bills against the subscription as intended.
    """
    env = dict(os.environ)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY"):
        env.pop(key, None)
    return env


def _call_claude(prompt: str, *, timeout_s: int = 600) -> str | None:
    """Invoke ``claude --print`` with the synthesis prompt. Returns stdout.

    Returns None on any failure — the caller should fall back to Ollama
    (see ``_call_ollama``) so the synthesizer never blocks the flywheel
    on a single LLM-provider outage.
    """
    bin_path = _resolve_claude_bin()
    try:
        result = subprocess.run(
            [bin_path, "--print"],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=_claude_subprocess_env(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("claude --print unavailable (bin=%s): %s", bin_path, exc)
        return None
    if result.returncode != 0:
        stderr_tail = (result.stderr or "")[:400]
        # Auth-error pattern: the credentials file (~/.claude/.credentials.json)
        # holds an OAuth refresh token for the Max-plan subscription. When it
        # expires server-side claude --print emits a 401 with
        # "Invalid authentication credentials" on stderr. The fix requires
        # interactive `claude /login` — there's no automated path. Tag the log
        # line so journalctl | grep CLAUDE_AUTH_ERROR catches it fast.
        is_auth_error = any(
            tok in stderr_tail.lower()
            for tok in ("invalid authentication", "401", "failed to authenticate")
        )
        if is_auth_error:
            logger.error(
                "CLAUDE_AUTH_ERROR claude --print returned 401 (bin=%s) — "
                "run `claude /login` on gmk to refresh the Max-plan session: %s",
                bin_path,
                stderr_tail,
            )
        else:
            logger.warning(
                "claude --print exited %d (bin=%s): %s",
                result.returncode,
                bin_path,
                stderr_tail,
            )
        return None
    return result.stdout


def _call_ollama(
    prompt: str,
    *,
    model: str | None = None,
    timeout_s: int = 600,
    base_url: str | None = None,
    temperature: float | None = None,
) -> str | None:
    """Free local fallback when claude is unavailable.

    Hits Ollama's /api/generate over HTTP. Lookup order for model:
      1. ``model`` arg (caller override)
      2. SIBYL_OLLAMA_MODEL env var
      3. ``qwen2.5:7b`` (default — pulled on gmk for synthesizer use)

    Returns None on any failure (model not pulled, ollama down, timeout).
    Tries to extract just the JSON payload if the model wraps it in
    markdown fences — the parsing layer downstream is strict.
    """
    import urllib.error
    import urllib.request

    base = base_url or os.environ.get("SIBYL_OLLAMA_URL", "http://localhost:11434")
    chosen_model = model or os.environ.get("SIBYL_OLLAMA_MODEL", "qwen2.5:7b")

    body = json.dumps(
        {
            "model": chosen_model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": 0.2 if temperature is None else temperature,
                "num_ctx": 16384,
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.warning("ollama call failed (model=%s, base=%s): %s", chosen_model, base, exc)
        return None
    text = payload.get("response")
    if not isinstance(text, str) or not text.strip():
        logger.warning("ollama returned empty response (model=%s)", chosen_model)
        return None
    return text


_PROVIDER_COUNTER_PATH = Path("data/llm_provider_stats.json")


def _record_provider_use(provider: str, *, ok: bool) -> None:
    """Append a single LLM-call outcome to the dashboard-visible counter.

    ``data/llm_provider_stats.json`` keeps running totals so the dashboard
    can surface 'preferred provider (claude) failed N times in last 24h,
    falling back to ollama'. If claude starts silently failing again
    (e.g. billing leak, expired session), the operator sees it on the
    dashboard rather than discovering it 15 days later.

    Best-effort: any IO failure is swallowed — the counter is observability,
    not a correctness primitive.
    """
    try:
        _PROVIDER_COUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
        if _PROVIDER_COUNTER_PATH.is_file():
            stats = json.loads(_PROVIDER_COUNTER_PATH.read_text())
        else:
            stats = {"by_provider": {}, "last_call": {}}
        bp = stats.setdefault("by_provider", {})
        bucket = bp.setdefault(provider, {"ok": 0, "fail": 0})
        bucket["ok" if ok else "fail"] += 1
        stats["last_call"] = {
            "provider": provider,
            "ok": ok,
            "ts": datetime.now(UTC).isoformat(),
        }
        _PROVIDER_COUNTER_PATH.write_text(json.dumps(stats, indent=2))
    except OSError:
        logger.debug("synth: could not write provider counter", exc_info=True)


def _call_llm(
    prompt: str, *, timeout_s: int = 600, ollama_temp: float | None = None
) -> tuple[str | None, str]:
    """Try claude (Max plan subscription) first, fall back to local Ollama.

    Order matters: claude has stronger structured-output discipline + the
    operator already pays for it. Ollama is the resilience layer — when
    claude is unreachable (network, billing, expired session), the
    synthesizer keeps running rather than going dark for a week.

    ``ollama_temp`` is forwarded only to the Ollama branch (the claude
    branch is untouched — ``claude --print`` has no temperature flag).

    Returns (output, provider_used) so the caller can log/print which
    backend actually answered. provider_used is one of 'claude', 'ollama',
    or 'none' if both failed.
    """
    out = _call_claude(prompt, timeout_s=timeout_s)
    if out:
        _record_provider_use("claude", ok=True)
        return out, "claude"
    _record_provider_use("claude", ok=False)
    logger.info("synth: claude unavailable, falling back to local ollama")
    out = _call_ollama(prompt, timeout_s=timeout_s, temperature=ollama_temp)
    if out:
        _record_provider_use("ollama", ok=True)
        return out, "ollama"
    _record_provider_use("ollama", ok=False)
    return None, "none"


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
    panel: dict[str, Any] | None = None,
    context_fingerprints: list[str] | None = None,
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
            detail=_provenance(
                {
                    "patterns": patterns,
                    "hypotheses": hypotheses,
                    "n_source_lessons": len(source_lesson_ids),
                    "synthesized_at": datetime.now(UTC).isoformat(),
                    **({"panel": panel} if panel is not None else {}),
                },
                context_fingerprints or [],
            ),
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
    extras: dict[str, dict[str, Any]] | None = None,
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
        if extras and title in extras:
            payload.update(extras[title])
        try:
            ticket_id = int(
                queue.enqueue(
                    "HYPOTHESIS",
                    payload,
                    caused_by_lesson_id=synth_lesson_id,
                )
            )
            enqueued.append(ticket_id)
            logger.info(
                "enqueued HYPOTHESIS ticket %d from synthesis: %s",
                ticket_id,
                title,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("failed to enqueue hypothesis %r: %s", title, exc)
    return enqueued


def _run_panel(
    args: argparse.Namespace,
    lessons: list[dict[str, Any]],
    tournament: dict[str, Any],
    conditioning: dict[str, Any],
    anti_titles: list[str],
    run_date: str,
    failed: list[Any] | None = None,
    failed_stats: dict[str, int] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]] | None:
    """WS2-B panel orchestration. Returns (final legacy dict, ticket extras,
    panel provenance) or None when 0 legs parsed (caller exits 1).

    Legs fail-soft; clustering/ranking are pure and fail-loud by design.
    """
    base_prompt = _build_synthesis_prompt(
        lessons,
        tournament,
        max_hypotheses=args.max_hypotheses,
        conditioning=conditioning,
    )
    evidence_ids, evidence_created = evidence_maps(lessons)

    leg_meta: list[dict[str, Any]] = []
    all_candidates: list[Candidate] = []
    all_patterns: list[dict[str, Any]] = []
    prior: list[Candidate] = []
    n_parsed = 0

    for lens in LENS_ORDER[: args.panel]:
        prompt = build_lens_prompt(
            lens, base_prompt, prior, anti_titles, failed=failed, failed_stats=failed_stats
        )
        temp = LENS_OLLAMA_TEMPS.get(lens)
        raw, provider = _call_llm(prompt, ollama_temp=temp)
        meta = {
            "lens": lens,
            "provider": provider,
            "ollama_temp": temp if provider == "ollama" else None,
            "n_candidates": 0,
            "n_dropped_axis": 0,
            "n_dropped_title": 0,
            "n_dropped_oversize": 0,
            "outcome": "provider_none",
        }
        if raw is not None:
            parsed = _parse_synthesis(raw)
            if parsed is None:
                meta["outcome"] = "parse_fail"
            else:
                n_parsed += 1
                v = validate_leg_output(lens, parsed, run_date, args.max_hypotheses)
                meta.update(
                    outcome="ok",
                    n_candidates=len(v.candidates),
                    n_dropped_axis=v.n_dropped_axis,
                    n_dropped_title=v.n_dropped_title,
                    n_dropped_oversize=v.n_dropped_oversize,
                )
                all_candidates.extend(v.candidates)
                all_patterns.extend(v.patterns)
                prior.extend(v.candidates)
        leg_meta.append(meta)
        print(f"[synthesis] leg {lens}: {meta['outcome']} ({meta['n_candidates']} candidates)")

    tier = quorum_tier(n_parsed)
    if tier == "abort":
        print("[synthesis] panel: 0 legs parsed; aborting", file=sys.stderr)
        return None
    if tier == "single_shot_fallback":
        return _run_fallback(args, lessons, base_prompt, anti_titles, run_date, leg_meta)

    clusters = cluster_candidates(all_candidates)
    reps = [select_representative(cl, evidence_ids) for cl in clusters]
    reps, judge_info = _maybe_judge(args, reps, run_date)
    ranked = rank_representatives(reps, evidence_ids, evidence_created)
    final, extras = assemble_final(
        ranked,
        all_patterns,
        tier=tier,
        n_raw_candidates=len(all_candidates),
        n_lenses=n_parsed,
        cap=min(FINAL_HYPOTHESIS_CAP, args.max_hypotheses),
    )
    provenance = _panel_provenance(tier, leg_meta, all_candidates, judge=judge_info)
    return final, extras, provenance


def _maybe_judge(
    args: argparse.Namespace, reps: list[Candidate], run_date: str
) -> tuple[list[Candidate], dict[str, Any] | None]:
    """Blind judge (spec §--judge): fires iff --judge AND >5 clusters.

    Receives ALL representatives uncapped; top-5 cap applies after
    scoring. Returns (possibly-filtered reps, judge provenance dict or
    None). Any failure → (reps, judge_info with outcome) — the code
    ranker downstream is the default anyway.
    """
    if not args.judge or len(reps) <= 5:
        return reps, None
    import random

    labeled = blind_labels(reps, random.Random(run_date))
    labels = [label for label, _ in labeled]
    raw, provider = _call_llm(build_judge_prompt(labeled), ollama_temp=0.2)
    judge_info: dict[str, Any] = {
        "provider": provider,
        "outcome": "provider_none",
        "scores": None,
    }
    if raw is not None:
        parsed = _parse_synthesis(raw)
        if isinstance(parsed, dict):
            scores = parse_judge_response(parsed, labels)
            kept = select_by_judge(labeled, scores)
            judge_info.update(outcome="ok", scores=scores)
            return (kept if kept else reps), judge_info
        else:
            judge_info["outcome"] = "parse_fail"
    return reps, judge_info


def _run_fallback(
    args: argparse.Namespace,
    lessons: list[dict[str, Any]],
    base_prompt: str,
    anti_titles: list[str],
    run_date: str,
    leg_meta: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]] | None:
    """Quorum tier single_shot_fallback (spec §Fallback call composition).

    Legacy prompt template over the ALREADY-gathered panel-cleansed
    evidence + the source_lesson_ids extension + anti-list — both appended
    here, never threaded through the builder (--panel 0 byte-identity).
    5th call, allowed: budget is advisory. --judge is ignored on this tier.
    """
    if args.judge:
        logger.warning("--judge ignored on single_shot_fallback tier")
    parts = [base_prompt, EXTENSION_INSTRUCTION]
    anti = build_anti_list_block(anti_titles)
    if anti:
        parts.append(anti)
    prompt = "\n\n".join(parts)
    print("[synthesis] quorum fallback: 1 leg parsed; running legacy template (5th call)")
    raw, provider = _call_llm(prompt)
    if raw is None:
        print("[synthesis] fallback call failed; aborting", file=sys.stderr)
        return None
    parsed = _parse_synthesis(raw)
    if parsed is None:
        print("[synthesis] fallback output not valid JSON; aborting", file=sys.stderr)
        return None
    v = validate_leg_output("fallback", parsed, run_date, args.max_hypotheses)
    leg_meta.append(
        {
            "lens": "fallback",
            "provider": provider,
            "ollama_temp": None,
            "n_candidates": len(v.candidates),
            "n_dropped_axis": v.n_dropped_axis,
            "n_dropped_title": v.n_dropped_title,
            "n_dropped_oversize": v.n_dropped_oversize,
            "outcome": "ok",
        }
    )
    evidence_ids, evidence_created = evidence_maps(lessons)
    ranked = rank_representatives(v.candidates, evidence_ids, evidence_created)
    final, extras = assemble_final(
        ranked,
        v.patterns,
        tier="single_shot_fallback",
        n_raw_candidates=len(v.candidates),
        n_lenses=1,
        cap=min(FINAL_HYPOTHESIS_CAP, args.max_hypotheses),
    )
    provenance = _panel_provenance("single_shot_fallback", leg_meta, v.candidates)
    return final, extras, provenance


def _panel_provenance(
    tier: str,
    leg_meta: list[dict[str, Any]],
    candidates: list[Candidate],
    judge: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The detail.panel block (spec §Provenance schema). ALL candidate
    bodies persisted — the denominator for per-lens hit-rate analytics."""
    return {
        "tier": tier,
        "legs": leg_meta,
        "candidates": [
            {
                "candidate_id": c.candidate_id,
                "lens": c.lens,
                "title": c.title,
                "rationale": c.rationale,
                "domain": c.domain,
                "feature_additions": c.feature_additions,
                "feature_subset": c.feature_subset,
                "source_lesson_ids": c.source_lesson_ids,
                "contributing_lenses": c.contributing_lenses,
                "selected": c.selected,
            }
            for c in candidates
        ],
        "judge": judge,
    }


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
    parser.add_argument(
        "--panel",
        type=int,
        default=0,
        choices=range(0, 5),
        help=(
            "Number of panel ideation legs (0 = legacy single-shot, the "
            "default and the daily wrapper's path). Weekly wrapper passes 4. "
            "1-3 run degraded tiers (1 degenerates to the legacy-template fallback, a 2-call week)."
        ),
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="Enable the blind LLM judge leg (only meaningful with --panel).",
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
    conditioning = _gather_conditioning_eval()

    # Get the synthesis JSON: from injection path (tests), from claude,
    # or skip.
    parsed: dict[str, Any] | None = None
    ticket_extras: dict[str, dict[str, Any]] | None = None
    panel_provenance: dict[str, Any] | None = None
    # Bound HERE, not only inside the panel branch: the legacy (--panel 0) and
    # inject paths never gather failures, and the lesson writer below reads this
    # on every path. Binding it in the branch alone would NameError on exactly
    # the path that must stay byte-identical.
    failed: list[Any] = []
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
        run_date = datetime.now(UTC).strftime("%Y-%m-%d")  # frozen at entry
        if args.panel > 0:
            from sibyl.learning.lessons import VALID_KINDS

            panel_kinds = sorted(VALID_KINDS - {"synthesis"})
            lessons = _gather_lessons(args.days, kinds=panel_kinds)
            anti_titles = _gather_recent_synthesis_titles()
            failed, failed_stats = _gather_failed_verdicts()
            if failed:
                print(
                    f"[synthesis] verdict archive: {failed_stats['rows']} prior failures "
                    f"({failed_stats['no_regime']} without a regime label)"
                )
            result = _run_panel(
                args,
                lessons,
                tournament,
                conditioning,
                anti_titles,
                run_date,
                failed=failed,
                failed_stats=failed_stats,
            )
            if result is None:
                print(json.dumps({"synthesis_lesson_id": None, "error": "panel_abort"}))
                return 1
            parsed, ticket_extras, panel_provenance = result
        else:
            if args.judge:
                logger.warning("--judge ignored without --panel; running legacy path")
            prompt = _build_synthesis_prompt(
                lessons,
                tournament,
                max_hypotheses=args.max_hypotheses,
                conditioning=conditioning,
            )
            print(f"[synthesis] calling LLM (claude → ollama fallback) ({len(prompt)} chars)...")
            raw, provider = _call_llm(prompt)
            if raw is None:
                print("[synthesis] both claude and ollama unavailable; aborting", file=sys.stderr)
                return 1
            print(f"[synthesis] used: {provider}")
            parsed = _parse_synthesis(raw)
            if parsed is None:
                print(
                    f"[synthesis] LLM output ({provider}) not valid JSON; aborting",
                    file=sys.stderr,
                )
                return 1
            ticket_extras, panel_provenance = None, None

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
            extras=ticket_extras,
        )
        return 0

    synth_id = _write_synthesis_lesson(
        parsed,
        source_lesson_ids=source_ids,
        panel=panel_provenance,
        # §6.1.1: the archive is NOT gate-contained -- it changes WHICH
        # hypotheses are proposed. Recording what was SHOWN is the mitigation.
        # Sliced to MAX_FAILED_BLOCK_ROWS so this matches the block exactly: the
        # reader fetches up to 40 and the block renders 25, so recording the
        # full fetch would claim as context rows the panel never saw.
        context_fingerprints=[
            f.subject_fingerprint for f in (failed or [])[:MAX_FAILED_BLOCK_ROWS]
        ],
    )
    if synth_id is not None:
        print(f"[synthesis] wrote lesson_id={synth_id}")

    ticket_ids = _enqueue_hypotheses(
        parsed,
        synth_lesson_id=synth_id,
        max_n=args.max_hypotheses,
        extras=ticket_extras,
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
