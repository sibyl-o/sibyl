"""Enforce models/CLEANUP_POLICY.md retention rules.

Phase B4 of plan 2026-05-18_v17-stack-comprehensive-fix-plan.md.

The policy doc has existed since 2026-05-09 but no code implemented
it — result on gmk was 78 untracked autopilot dirs + 48 deprecated
registry entries never archived. This script + the matching daily
systemd timer fix that.

Policy (verbatim from models/CLEANUP_POLICY.md):

| Status              | Retention                                              |
|---------------------|--------------------------------------------------------|
| production          | Permanent (no ADR — never touched here)                |
| shadow_production   | Permanent until promoted or rejected                   |
| candidate           | Permanent until decision (this script ignores)         |
| experimental        | Keep last 5 per domain by training date; archive older |
| deprecated          | Archive after 90 days to models/_archive/, retain entry|
| failed              | Delete after 30 days, retain entry with reason         |

"Archive" = move ``models/<id>/`` to ``models/_archive/<id>/`` and
update the registry entry's ``path`` field. Registry entry stays
visible so model lookups by historical id still return metadata.

"Delete" = ``rm -rf models/<id>/``. Registry entry stays with the
``failed`` status so the failure is still discoverable in audits.

Usage::

    uv run python scripts/cleanup_models.py --dry-run --json
    uv run python scripts/cleanup_models.py            # live

The systemd timer (``sibyl-cleanup-models.timer``) invokes this once
daily at 04:00 UTC.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# Policy constants — kept in code rather than in the markdown so the
# numeric thresholds are testable.
EXPERIMENTAL_KEEP_N: int = 5
DEPRECATED_ARCHIVE_AFTER_DAYS: int = 90
FAILED_DELETE_AFTER_DAYS: int = 30

# Grace period for newly-trained experimental models. Without it the
# "keep last 5 per domain" rule fires immediately after an operator
# kicks off a manual ablation that pushes the per-domain count past 5
# — the new entry gets archived inside the same hour as training
# completes, before the operator has time to promote it to
# `shadow_production`. The 2026-05-25 PR-2.E3 ablation outputs lost
# this race; F2 (#409) documents the workaround.
#
# 24h is enough that the daily cleanup timer at 00:03 won't sweep
# something trained yesterday afternoon, while still leaving the
# "keep last 5" guarantee intact on a steady-state cadence.
EXPERIMENTAL_GRACE_PERIOD_HOURS: int = 24

# A PRE-REGISTERED challenger family is outside EVERY retention pass. Its θ rows are the
# family's multiple-testing record: ``weather_predictor.family_trial_count`` counts them
# and is never reset, and each row's path holds the θ's params.json provenance. On gmk,
# 2026-10-01 13:58Z, the keep-5 rule archived 7 of ``weather_logit_blend_v1``'s 12 θ and
# rewrote their registry paths to a relative ``models/_archive/<θ>``. A θ the canary
# retires goes to ``deprecated`` (archived after 90 d) and one marked ``failed`` would be
# DELETED after 30 d, so all three passes skip it (R1 W4). The tag is copied here, not
# imported (the predictor's import pulls the scorer, ~2.7 s, into a daily cleanup); a
# test pins it equal to ``weather_predictor.FAMILY_TAG``. These rows never count toward
# ``keep_n`` either.
PROTECTED_FAMILY_TAGS: frozenset[str] = frozenset({"weather_logit_blend_v1"})


def _served_dirs(domain: str) -> list[Path] | None:
    """The ``model_dir``s a serving book of ``domain`` loads (wxfreeze R2), or None when they
    cannot be read: then NOTHING in the domain is touched (fail closed).

    A book pins its dir in its config, not the registry (``models/weather_v2``). So a
    manual promote that demoted weather_v2 to ``deprecated``, or an ``experimental``
    weather_v2 row past the newest 5, would otherwise move the served dir to ``_archive``.
    """
    try:
        from sibyl.autopilot.retrain_freeze import serving_model_dirs

        return serving_model_dirs(domain)
    except Exception:  # noqa: BLE001 — an unreadable book config protects, never exposes
        logger.warning(
            "cleanup: the serving model dirs of %s cannot be read; touching nothing in it",
            domain,
            exc_info=True,
        )
        return None


def _is_protected(entry: Any, repo: Path, served: list[Path] | None) -> bool:
    """No retention pass touches the row: a pre-registered family's (R1 W4), one whose path
    is, or is inside, a ``model_dir`` a serving book loads (R2), or any row of a domain
    whose served dirs cannot be read (``served`` None)."""
    if PROTECTED_FAMILY_TAGS.intersection(entry.tags or []):
        return True
    if served is None:
        return True
    path = _model_path(repo, entry.path).resolve()
    return any(path == s or s in path.parents for s in served)


# Domains we sweep. Sourced from CLAUDE.md "7 domains" + "futures"
# (ADR-003) + the "sector" historic experimental entry. Adding a
# domain later is one line.
DOMAINS: tuple[str, ...] = (
    "crypto",
    "equities",
    "mlb",
    "nfl",
    "nhl",
    "weather",
    "economics",
    "futures",
    "sector",
)


def _parse_iso(s: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp; return None if unparseable."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, TypeError):
        return None


def _age_days(when: datetime | None, now: datetime) -> float:
    if when is None:
        return float("inf")  # missing timestamp → eligible for cleanup
    return (now - when).total_seconds() / 86400.0


def _domain_archive_dir(repo: Path) -> Path:
    return repo / "models" / "_archive"


def _model_path(repo: Path, entry_path: str) -> Path:
    """Resolve a registry entry's path string to a Path under the repo.

    The registry stores paths relative to repo root in most cases but
    occasionally absolute. Handle both.
    """
    p = Path(entry_path)
    return p if p.is_absolute() else repo / p


def _skip_worktree_tracked(repo: Path, src: Path) -> int:
    """``git update-index --skip-worktree`` every tracked file under ``src`` so a
    subsequent move/delete doesn't dirty the prod working tree (ADR-011 addendum).

    The bytes still go to ``models/_archive/`` + borg; this only suppresses git's
    view of the now-deleted tracked path, which is what otherwise left a ``D`` on
    the gmk checkout and fought ``git pull``. Best-effort and fail-soft: a non-git
    checkout, an untracked dir, or a missing ``git`` is a no-op (returns 0) —
    cleanup must never crash on this. Returns the number of files marked.
    """
    try:
        rel = src.relative_to(repo)
    except ValueError:
        return 0
    try:
        ls = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "-z", "--", str(rel)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if ls.returncode != 0:
            return 0
        tracked = [t for t in ls.stdout.split("\0") if t]
        if not tracked:
            return 0
        subprocess.run(
            ["git", "-C", str(repo), "update-index", "--skip-worktree", "--", *tracked],
            capture_output=True,
            timeout=30,
        )
        return len(tracked)
    except Exception:  # noqa: BLE001 — never let cleanup fail on a git hiccup
        logger.warning("skip-worktree pre-removal failed for %s (continuing)", src, exc_info=True)
        return 0


def _archive_one(
    repo: Path,
    entry: Any,
    registry: Any,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """Move the model dir to ``models/_archive/`` and update registry path."""
    src = _model_path(repo, entry.path)
    archive_dir = _domain_archive_dir(repo)
    dst = archive_dir / src.name

    result = {
        "model_id": entry.model_id,
        "domain": entry.domain,
        "status": entry.status,
        "from": str(src.relative_to(repo)) if src.is_relative_to(repo) else str(src),
        "to": f"models/_archive/{src.name}",
        "action": "archive",
    }

    if dry_run:
        result["dry_run"] = True
        return result

    if not src.exists():
        # Path already missing — just update the registry pointer.
        logger.warning("archive: source %s missing; updating registry path only", src)
    else:
        archive_dir.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            # Collision (re-running script after partial run); leave src
            # in place and just point registry at the existing archive.
            logger.warning(
                "archive: dst %s already exists; leaving src + repointing registry",
                dst,
            )
        else:
            n = _skip_worktree_tracked(repo, src)
            if n:
                logger.info("archive: skip-worktree'd %d tracked file(s) under %s", n, src.name)
            shutil.move(str(src), str(dst))

    # Update registry entry's path
    entry.path = f"models/_archive/{src.name}"
    registry.register(entry)
    return result


def _delete_one(
    repo: Path,
    entry: Any,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """rm -rf the model directory. Keep the registry entry."""
    src = _model_path(repo, entry.path)
    result = {
        "model_id": entry.model_id,
        "domain": entry.domain,
        "status": entry.status,
        "path": str(src.relative_to(repo)) if src.is_relative_to(repo) else str(src),
        "action": "delete",
    }
    if dry_run:
        result["dry_run"] = True
        return result
    if src.exists():
        n = _skip_worktree_tracked(repo, src)
        if n:
            logger.info("delete: skip-worktree'd %d tracked file(s) under %s", n, src.name)
        shutil.rmtree(src)
    return result


def archive_aged_deprecated(
    repo: Path,
    registry: Any,
    domain: str,
    *,
    now: datetime,
    dry_run: bool,
) -> list[dict[str, Any]]:
    """Archive deprecated entries older than DEPRECATED_ARCHIVE_AFTER_DAYS."""
    cutoff_days = DEPRECATED_ARCHIVE_AFTER_DAYS
    results: list[dict[str, Any]] = []
    served = _served_dirs(domain)
    for entry in registry.list_all(domain=domain, status="deprecated"):
        # Skip already-archived (path already under _archive/), a family's θ, a served dir
        if entry.path.startswith("models/_archive/") or _is_protected(entry, repo, served):
            continue
        when = _parse_iso(entry.trained_at) or _parse_iso(entry.registered_at)
        if _age_days(when, now) >= cutoff_days:
            results.append(_archive_one(repo, entry, registry, dry_run=dry_run))
    return results


def delete_aged_failed(
    repo: Path,
    registry: Any,
    domain: str,
    *,
    now: datetime,
    dry_run: bool,
) -> list[dict[str, Any]]:
    """Delete failed entries older than FAILED_DELETE_AFTER_DAYS."""
    cutoff_days = FAILED_DELETE_AFTER_DAYS
    results: list[dict[str, Any]] = []
    served = _served_dirs(domain)
    for entry in registry.list_all(domain=domain, status="failed"):
        if _is_protected(entry, repo, served):
            continue
        when = _parse_iso(entry.trained_at) or _parse_iso(entry.registered_at)
        if _age_days(when, now) >= cutoff_days:
            results.append(_delete_one(repo, entry, dry_run=dry_run))
    return results


def trim_experimental(
    repo: Path,
    registry: Any,
    domain: str,
    *,
    dry_run: bool,
    keep_n: int = EXPERIMENTAL_KEEP_N,
    now: datetime | None = None,
    grace_period_hours: int = EXPERIMENTAL_GRACE_PERIOD_HOURS,
) -> list[dict[str, Any]]:
    """Archive experimental entries beyond the last ``keep_n`` by training date.

    Sort by ``trained_at`` descending; keep the first ``keep_n`` plus
    any entry younger than ``grace_period_hours`` (default 24h);
    archive the rest. Archive (not delete) so historical artifacts
    remain inspectable.

    The grace period prevents the "operator runs manual ablation →
    immediately archived before promotion" race that bit the
    2026-05-25 PR-2.E3 ablations. Without it a domain at the
    ``keep_n`` ceiling instantly archives the new train; with it the
    operator has a full day to flip status to ``shadow_production``
    (which is permanent-retention).
    """
    entries = registry.list_all(domain=domain, status="experimental")
    # Skip already-archived (path under _archive/), a pre-registered family's θ, a served dir
    served = _served_dirs(domain)
    candidates = [
        e
        for e in entries
        if not e.path.startswith("models/_archive/") and not _is_protected(e, repo, served)
    ]
    if len(candidates) <= keep_n:
        return []
    now = now or datetime.now(UTC)
    grace_cutoff = now - timedelta(hours=grace_period_hours)

    # Sort by training date, newest first
    sorted_entries = sorted(
        candidates,
        key=lambda e: _parse_iso(e.trained_at) or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    # Past the keep_n cap, archive only those trained more than
    # grace_period_hours ago. Younger entries are protected from this
    # cycle and will be re-evaluated tomorrow.
    over_cap = sorted_entries[keep_n:]
    to_archive = [
        e
        for e in over_cap
        if (_parse_iso(e.trained_at) or datetime.min.replace(tzinfo=UTC)) < grace_cutoff
    ]
    return [_archive_one(repo, e, registry, dry_run=dry_run) for e in to_archive]


def run_cleanup(
    repo: Path,
    registry: Any,
    *,
    now: datetime,
    dry_run: bool,
    domains: tuple[str, ...] = DOMAINS,
) -> dict[str, list[dict[str, Any]]]:
    """Apply the full retention policy. Returns a per-action summary."""
    summary: dict[str, list[dict[str, Any]]] = {
        "archived_deprecated": [],
        "deleted_failed": [],
        "trimmed_experimental": [],
    }
    for domain in domains:
        summary["archived_deprecated"].extend(
            archive_aged_deprecated(repo, registry, domain, now=now, dry_run=dry_run)
        )
        summary["deleted_failed"].extend(
            delete_aged_failed(repo, registry, domain, now=now, dry_run=dry_run)
        )
        summary["trimmed_experimental"].extend(
            trim_experimental(repo, registry, domain, dry_run=dry_run, now=now)
        )
    return summary


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--repo",
        default=".",
        help="Repo root (default: cwd). models/ and models/_archive/ are under this.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan; no filesystem or registry mutations.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a JSON summary as the final stdout line.",
    )
    p.add_argument(
        "--domain",
        action="append",
        choices=list(DOMAINS),
        help="Limit to one domain (repeatable). Default: all known domains.",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    from sibyl.models.registry import ModelRegistry

    repo = Path(args.repo).resolve()
    registry = ModelRegistry(path=repo / "models" / "registry.json")
    domains = tuple(args.domain) if args.domain else DOMAINS

    now = datetime.now(UTC)
    summary = run_cleanup(repo, registry, now=now, dry_run=args.dry_run, domains=domains)

    n_archived = len(summary["archived_deprecated"]) + len(summary["trimmed_experimental"])
    n_deleted = len(summary["deleted_failed"])
    mode = "DRY-RUN" if args.dry_run else "LIVE"
    logger.info(
        "%s: archived=%d deleted=%d "
        "(deprecated_archived=%d experimental_trimmed=%d failed_deleted=%d)",
        mode,
        n_archived,
        n_deleted,
        len(summary["archived_deprecated"]),
        len(summary["trimmed_experimental"]),
        len(summary["deleted_failed"]),
    )

    if args.json:
        print(json.dumps({"dry_run": args.dry_run, "summary": summary}, default=str))

    return 0


if __name__ == "__main__":
    sys.exit(main())
