#!/usr/bin/env python3
"""Playbook synthesizer — distill reusable how-to playbooks from trajectories.

The procedural sibling of ``scripts/weekly_lessons_synthesis.py``. Where
that script turns raw *lessons* into invariants + hypotheses, this one
turns *successful trajectories* (kill-switch trips that resolved,
tickets that completed, positive-outcome lessons) into ``playbooks`` —
the diagnose→fix→verify steps that worked, keyed by ``signature`` so the
KSI / architect / conditioner can retrieve them next time the same class
of event fires.

Pipeline:
  1. ``_gather_trajectories`` — pull resolved trajectories, enrich with
     full detail from the LanceDB trajectory index.
  2. ``_group_by_signature`` — group by (trigger_kind, signature); only
     groups with ≥ min_group members are distilled (one-offs aren't
     reusable procedure yet).
  3. For each group, ``call_llm`` (claude → ollama fallback, shared
     contract) returns one strict-JSON playbook; ``PlaybookStore.write``
     persists it, superseding any active same-signature playbook.
  4. ``recompute_scores`` refreshes success scores. Auto-deprecation is
     quarantined per ADR-021 Phase 0 (fail-safe + default-off
     ``SIBYL_PLAYBOOK_AUTODEPRECATE``) until a resolver wires real outcomes.
  5. ``export_skills`` writes high-success playbooks to ``skills/`` as
     agentskills.io SKILL.md files (OpenClaw / Claude Code interop) — also
     quarantined per ADR-021 Phase 0 (default-off ``SIBYL_PLAYBOOK_EXPORT_SKILLS``).

Usage:
    sibyl-playbook-synthesis                      # synthesize + persist
    sibyl-playbook-synthesis --dry-run            # print plan, write nothing
    sibyl-playbook-synthesis --inject-json p.json # bypass LLM (tests/backfill)
    sibyl-playbook-synthesis --days 30 --min-group 2
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("playbook_synthesis")

SYNTHESIS_WINDOW_DAYS = 14
DEFAULT_MIN_GROUP = 2
#: Only export playbooks at or above this success_score as SKILL.md.
SKILL_EXPORT_MIN_SCORE = 0.6
SKILLS_DIR = Path("skills")

#: ADR-021 Phase 0 quarantine (measurement-first flywheel cleanup). With no
#: resolver wired, every playbook's ``success_score`` is frozen at 0.0, so the
#: ``>= SKILL_EXPORT_MIN_SCORE`` filter exports *nothing* useful — and a
#: structurally-empty export each run is churn, not signal. Gated default-off;
#: flip to ``1`` only once a resolver lands and scores are real.
EXPORT_SKILLS_ENV = "SIBYL_PLAYBOOK_EXPORT_SKILLS"


def _export_skills_enabled() -> bool:
    """True only if the operator has opted into SKILL.md export (ADR-021)."""
    return os.environ.get(EXPORT_SKILLS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _normalize_signature(raw: str) -> str:
    """Normalize a trajectory key into a stable playbook signature.

    Mirrors the anomaly_router dedup-key shape but strips the trailing
    per-day date component so playbooks group across days. Lower-cased,
    whitespace collapsed.
    """
    sig = (raw or "").strip().lower()
    # Drop a trailing ISO date segment (``...:2026-05-28``) if present.
    sig = re.sub(r":\d{4}-\d{2}-\d{2}$", "", sig)
    sig = re.sub(r"\s+", " ", sig)
    return sig


# ── gather ─────────────────────────────────────────────────────────


def _gather_ksi_trajectories(days: int) -> list[dict[str, Any]]:
    """Resolved kill-switch trajectories from the KSI artifact dir.

    A trajectory counts as *successful* (worth distilling) when its
    packet recorded a ``pr_url`` (a fix was produced + merged). The
    response body is the procedural raw material.
    """
    from sibyl.learning.trajectory_index import KSI_ARTIFACT_DIR

    out: list[dict[str, Any]] = []
    if not KSI_ARTIFACT_DIR.is_dir():
        return out
    cutoff = datetime.now(UTC).timestamp() - days * 86400
    for packet_path in sorted(KSI_ARTIFACT_DIR.glob("*.json")):
        try:
            if packet_path.stat().st_mtime < cutoff:
                continue
            packet = json.loads(packet_path.read_text())
        except (OSError, ValueError):
            continue
        payload = packet.get("trip_payload") or {}
        reason = str(payload.get("reason") or "")
        if not reason:
            continue
        trip_id = str(packet.get("trip_id") or packet_path.name.split(".")[0])
        resp_path = KSI_ARTIFACT_DIR / f"{trip_id}.response.md"
        body = resp_path.read_text() if resp_path.is_file() else ""
        # Only distill resolved trips (a fix was produced) — unresolved
        # ones become research tickets via the KSI no-match bridge, not
        # playbooks.
        if not packet.get("pr_url"):
            continue
        out.append(
            {
                "trigger_kind": "kill_switch",
                "signature": _normalize_signature(reason),
                "domain": packet.get("domain"),
                "evidence_id": f"kill_switch:{trip_id}",
                "outcome": f"pr:{packet.get('pr_url')}",
                "detail": body[:4000],
            }
        )
    return out


def _gather_ticket_trajectories(days: int) -> list[dict[str, Any]]:
    """Completed research tickets joined to their outcome lessons.

    Uses the ``caused_by_ticket_id`` FK (migration 023) to find the
    lesson that closed a ticket — that lesson's summary is the
    distilled procedural outcome. Best-effort; returns ``[]`` if PG is
    unavailable.
    """
    out: list[dict[str, Any]] = []
    try:
        from sibyl.learning.lessons import LessonsStore

        store = LessonsStore()
        lessons = store.list_recent(days=days, limit=500)
    except Exception as exc:  # noqa: BLE001
        logger.debug("ticket trajectory gather skipped: %s", exc)
        return out
    for lesson in lessons:
        if lesson.caused_by_ticket_id is None:
            continue
        out.append(
            {
                "trigger_kind": "retrain" if lesson.kind == "auto_promotion" else "anomaly",
                "signature": _normalize_signature(lesson.domain or lesson.kind),
                "domain": lesson.domain,
                "evidence_id": f"lesson:{lesson.id}",
                "outcome": f"ticket:{lesson.caused_by_ticket_id}",
                "detail": lesson.summary,
            }
        )
    return out


def _enrich(traj: dict[str, Any]) -> dict[str, Any]:
    """Pull fuller detail for a trajectory from the LanceDB index."""
    try:
        from sibyl.learning import trajectory_index

        hits = trajectory_index.search(traj.get("detail", "") or traj["signature"], limit=1)
        if hits:
            traj = {**traj, "indexed": hits[0]}
    except Exception:  # noqa: BLE001
        pass
    return traj


def _gather_trajectories(days: int) -> list[dict[str, Any]]:
    """All candidate trajectories for distillation this pass."""
    trajectories = _gather_ksi_trajectories(days) + _gather_ticket_trajectories(days)
    return [_enrich(t) for t in trajectories]


# ── group + parse ────────────────────────────────────────────────


def _group_by_signature(
    trajectories: list[dict[str, Any]],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Group trajectories by (trigger_kind, normalized signature)."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for t in trajectories:
        key = (t["trigger_kind"], t["signature"])
        groups.setdefault(key, []).append(t)
    return groups


# GEPA-optimizable template (stage A): a module-level string constant so
# sibyl.optim's StringConstantsArtifact can target it. Plain assignment, not
# annotated — the artifact's AST index only matches bare str-constant Assign
# nodes. Literal JSON braces are doubled for .format(); braces inside the
# SUBSTITUTED trajectories JSON are safe (.format() parses only the
# template). Placeholders must stay in sync with ``_build_prompt``; the
# byte-identity pin lives in tests/unit/learning/test_gepa_prompt_goldens.py.
DISTILL_PROMPT_TEMPLATE = """\
You are the Sibyl trading system's playbook synthesizer.

Below are {n_members} past trajectories that all share the trigger
kind `{trigger_kind}` and signature `{signature}` — the same class of
event resolved successfully more than once. Distill ONE reusable
playbook: the diagnose → fix → verify steps that worked. Be concrete and
cite evidence ids.

OUTPUT FORMAT (return EXACTLY this JSON, no prose, no markdown fences):

{{
  "signature": "{signature}",
  "trigger_kind": "{trigger_kind}",
  "domain": "equities|crypto|infra|meta|null",
  "title": "imperative one-line title (<=100 chars)",
  "applies_to": {{"regimes": [], "reasons": [], "notes": "match hints"}},
  "transferable": false,
  "steps": [
    {{"phase": "diagnose", "text": "what to check first", "evidence_ids": ["kill_switch:42"]}},
    {{"phase": "fix", "text": "the change that resolved it", "evidence_ids": []}},
    {{"phase": "verify", "text": "how to confirm the fix held", "evidence_ids": []}}
  ],
  "evidence_ids": ["kill_switch:42", "kill_switch:57"]
}}

Rules:
- Every step.phase MUST be one of: diagnose, fix, verify.
- Set transferable=true ONLY if the procedure is domain-agnostic.
- Cite only evidence_ids that appear in the trajectories below.
- If the trajectories don't actually share a coherent procedure, return
  {{"skip": true}} and nothing else.

TRAJECTORIES:
```json
{trajectories_json}
```

Return ONLY the JSON."""


def _build_prompt(trigger_kind: str, signature: str, members: list[dict[str, Any]]) -> str:
    """Assemble the distillation prompt for one signature group."""
    return DISTILL_PROMPT_TEMPLATE.format(
        n_members=len(members),
        trigger_kind=trigger_kind,
        signature=signature,
        trajectories_json=json.dumps(members, default=str, indent=2)[:20000],
    )


def _parse_playbook(raw: str) -> dict[str, Any] | None:
    """Extract + validate a single playbook JSON from an LLM response.

    Tolerates code-fence wrapping. Returns ``None`` on parse failure or
    when the model signals ``{"skip": true}``. Validates step phases so a
    malformed payload never reaches ``PlaybookStore.write``.
    """
    text = raw.strip()
    for fence in ("```json", "```"):
        if text.startswith(fence):
            text = text[len(fence) :].lstrip()
            if text.endswith("```"):
                text = text[:-3].rstrip()
            break
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("playbook JSON parse failed: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    if data.get("skip"):
        return None
    required = {"signature", "trigger_kind", "title", "steps"}
    if not required.issubset(data):
        logger.warning("playbook JSON missing keys: %s", required - set(data))
        return None
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    for step in steps:
        if not isinstance(step, dict) or step.get("phase") not in {"diagnose", "fix", "verify"}:
            logger.warning("playbook step has invalid phase: %r", step)
            return None
    return data


# ── write + supersede ────────────────────────────────────────────


def _persist_playbook(parsed: dict[str, Any], *, dry_run: bool) -> int | None:
    """Write one playbook, superseding an active same-signature one."""
    if dry_run:
        print(
            f"  [dry-run] would write playbook: {parsed.get('title')} ({parsed.get('signature')})"
        )
        return None
    from sibyl.learning.playbook_store import PlaybookStore

    store = PlaybookStore()
    domain = parsed.get("domain")
    if domain in ("null", "", None):
        domain = None
    try:
        new_id = store.write(
            trigger_kind=parsed["trigger_kind"],
            signature=parsed["signature"],
            title=parsed["title"][:200],
            steps=parsed["steps"],
            applies_to=parsed.get("applies_to") or {},
            domain=domain,
            source_trajectory_ids=parsed.get("evidence_ids") or [],
            transferable=bool(parsed.get("transferable")),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("playbook write failed (%s): %s", parsed.get("signature"), exc)
        return None
    # Supersede a prior active playbook for the same signature/kind.
    try:
        prior = store.lookup_by_signature(
            parsed["trigger_kind"], parsed["signature"], domain, limit=5
        )
        for pb in prior:
            if pb.id != new_id:
                store.supersede(pb.id, new_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("supersede skipped for %s: %s", parsed.get("signature"), exc)
    return new_id


# ── SKILL.md export (Phase 7 / booster C) ─────────────────────────


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48] or "playbook"


def _skill_md(pb: dict[str, Any]) -> str:
    """Render a playbook dict as an agentskills.io SKILL.md document."""
    lines = [
        "---",
        f"name: playbook-{_slug(pb['signature'])}",
        f"description: {pb['title']}",
        "---",
        "",
        f"# {pb['title']}",
        "",
        f"- **Trigger**: `{pb['trigger_kind']}`  ",
        f"- **Signature**: `{pb['signature']}`  ",
        f"- **Domain**: {pb.get('domain') or 'any'}  ",
        f"- **Success score**: {pb.get('success_score', 0):.2f} "
        f"({pb.get('times_succeeded', 0)}/{pb.get('times_applied', 0)} applications)",
        "",
        "## Procedure",
        "",
    ]
    for phase in ("diagnose", "fix", "verify"):
        steps = [s for s in pb.get("steps", []) if s.get("phase") == phase]
        if steps:
            lines.append(f"### {phase.capitalize()}")
            for s in steps:
                lines.append(f"- {s.get('text', '')}")
            lines.append("")
    return "\n".join(lines)


def export_skills(*, dry_run: bool = False) -> list[str]:
    """Write high-success active playbooks to ``skills/`` as SKILL.md.

    Returns the list of slugs written. Git-tracked, regenerated each run.

    Quarantined per ADR-021 Phase 0: a no-op (returns ``[]``) unless the operator
    has set :data:`EXPORT_SKILLS_ENV`. Until a resolver populates real success
    scores, the ``>= SKILL_EXPORT_MIN_SCORE`` filter would export nothing anyway,
    so the export is gated off to avoid empty-churn passes. The rendering helpers
    (:func:`_skill_md`, :func:`_slug`) are unchanged and still unit-tested.
    """
    if not _export_skills_enabled():
        logger.debug(
            "skill export quarantined (ADR-021 Phase 0): set %s=1 to enable", EXPORT_SKILLS_ENV
        )
        return []
    try:
        from sibyl.learning.playbook_store import PlaybookStore

        playbooks = PlaybookStore().list_active(limit=500)
    except Exception as exc:  # noqa: BLE001
        logger.debug("skill export gather skipped: %s", exc)
        return []
    written: list[str] = []
    for pb in playbooks:
        if pb.success_score < SKILL_EXPORT_MIN_SCORE:
            continue
        slug = _slug(pb.signature)
        if dry_run:
            print(f"  [dry-run] would export skill: playbook-{slug}")
            written.append(slug)
            continue
        skill_dir = SKILLS_DIR / f"playbook-{slug}"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(_skill_md(pb.to_dict()))
        written.append(slug)
    return written


# ── main ───────────────────────────────────────────────────────────


def _run_inject(path: str, *, dry_run: bool) -> int:
    """Bypass the LLM: read playbook spec(s) from a JSON file and persist."""
    try:
        data = json.loads(Path(path).read_text())
    except Exception as exc:  # noqa: BLE001
        print(f"[playbook] inject path read failed: {exc}", file=sys.stderr)
        return 1
    specs = data if isinstance(data, list) else [data]
    written = 0
    for spec in specs:
        parsed = _parse_playbook(json.dumps(spec))
        if parsed is None:
            print(f"[playbook] inject spec invalid, skipping: {spec.get('signature')}")
            continue
        pid = _persist_playbook(parsed, dry_run=dry_run)
        if pid is not None or dry_run:
            written += 1
    if not dry_run:
        # Keep active set self-maintaining even for inject/backfill workflows.
        try:
            from sibyl.learning.playbook_store import PlaybookStore

            PlaybookStore().recompute_scores()
        except Exception as exc:  # noqa: BLE001
            logger.debug("inject recompute_scores skipped: %s", exc)
    print(json.dumps({"injected": written, "dry_run": dry_run}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print plan, write nothing")
    parser.add_argument("--days", type=int, default=SYNTHESIS_WINDOW_DAYS, help="Lookback window")
    parser.add_argument(
        "--min-group", type=int, default=DEFAULT_MIN_GROUP, help="Min trajectories per signature"
    )
    parser.add_argument(
        "--inject-json", type=str, default=None, help="Pre-built playbook JSON (bypasses LLM)"
    )
    parser.add_argument("--no-export-skills", action="store_true", help="Skip SKILL.md export")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.inject_json:
        return _run_inject(args.inject_json, dry_run=args.dry_run)

    # Refresh the trajectory index from disk before gathering.
    try:
        from sibyl.learning import trajectory_index

        trajectory_index.scan_and_index()
    except Exception as exc:  # noqa: BLE001
        logger.debug("trajectory scan skipped: %s", exc)

    print(f"[playbook] gathering trajectories from last {args.days}d...")
    trajectories = _gather_trajectories(args.days)
    groups = _group_by_signature(trajectories)
    distillable = {k: v for k, v in groups.items() if len(v) >= args.min_group}
    print(
        f"[playbook] {len(trajectories)} trajectories, {len(groups)} signatures, "
        f"{len(distillable)} distillable (>= {args.min_group})"
    )

    from sibyl.learning.claude_print_invoker import call_llm

    written_ids: list[int] = []
    for (trigger_kind, signature), members in distillable.items():
        prompt = _build_prompt(trigger_kind, signature, members)
        raw, provider = call_llm(prompt)
        if raw is None:
            print(f"[playbook] LLM unavailable for {signature}; skipping")
            continue
        parsed = _parse_playbook(raw)
        if parsed is None:
            print(f"[playbook] no coherent playbook for {signature} (provider={provider})")
            continue
        pid = _persist_playbook(parsed, dry_run=args.dry_run)
        if pid is not None:
            written_ids.append(pid)
            print(f"[playbook] wrote playbook_id={pid}: {parsed['title']}")

    # Self-improvement: refresh scores + auto-deprecate stale playbooks.
    if not args.dry_run:
        try:
            from sibyl.learning.playbook_store import PlaybookStore

            PlaybookStore().recompute_scores()
        except Exception as exc:  # noqa: BLE001
            logger.debug("recompute_scores skipped: %s", exc)

    # Refit the operator model on confirmed/denied chat actions.
    if not args.dry_run:
        try:
            from sibyl.learning.operator_model import OperatorModel

            OperatorModel().fit()
        except Exception as exc:  # noqa: BLE001
            logger.debug("operator_model refit skipped: %s", exc)

    skills: list[str] = []
    if not args.no_export_skills:
        skills = export_skills(dry_run=args.dry_run)

    print(
        json.dumps(
            {
                "playbook_ids": written_ids,
                "n_trajectories": len(trajectories),
                "n_distillable": len(distillable),
                "skills_exported": len(skills),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
