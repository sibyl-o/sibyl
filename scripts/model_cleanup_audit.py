#!/usr/bin/env python3
"""Audit + (optionally) execute the model-registry cleanup policy.

Implements ``models/CLEANUP_POLICY.md`` (revised 2026-05-09). The policy
file lists the rules in prose; this script automates the enforcement.

Rules in priority order
-----------------------
1. **NEVER touch** ``production`` or ``shadow_production`` entries.
2. **NEVER touch** Bayesian-flagged directories (5 specific ones —
   ``*_bayesian_v1`` per the policy's "What stays forever" section).
3. **DELETE** ``failed`` entries with ``trained_at > 30 days ago``.
   Registry entry retained (records the failure reason); on-disk dir
   removed.
4. **ARCHIVE** ``deprecated`` entries with ``trained_at > 90 days ago``.
   Move ``models/<name>/`` -> ``models/_archive/<name>/``; update the
   registry entry with ``archived_at`` + ``archived_path``.
5. **TRIM EXPERIMENTAL**: per-domain, keep only the 5 most-recent
   ``experimental`` entries by ``trained_at``; archive older ones.

Safety
------
- ``--dry-run`` is the default. Pass ``--execute`` to apply.
- Idempotent: re-running after an execute is a no-op.
- Per-row error handling: one bad entry can't break the rest.
- Last-line JSON summary for routine consumption.

Usage
-----
::

    # Audit (no writes):
    uv run python scripts/model_cleanup_audit.py

    # Apply:
    uv run python scripts/model_cleanup_audit.py --execute

    # Limit to one rule (e.g. only the deprecated archive sweep):
    uv run python scripts/model_cleanup_audit.py --rules deprecated

    # Custom registry path (testing):
    uv run python scripts/model_cleanup_audit.py --registry path/to/registry.json
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger("model_cleanup_audit")

DEFAULT_REGISTRY: Final[Path] = Path("models/registry.json")
ARCHIVE_DIRNAME: Final[str] = "_archive"

# Statuses we never touch. Production + shadow_production carry the
# strongest "forever" guarantee from CLEANUP_POLICY.md.
PROTECTED_STATUSES: Final[frozenset[str]] = frozenset({"production", "shadow_production"})

# Pre-registered challenger families (a copy of cleanup_models.PROTECTED_FAMILY_TAGS,
# pinned equal by a test): rows tagged with one are never touched.
PROTECTED_FAMILY_TAGS: Final[frozenset[str]] = frozenset({"weather_logit_blend_v1"})

# Hand-curated list of Bayesian models that encode irreproducible Stan
# posterior draws (see CLEANUP_POLICY.md §"What stays forever"). The
# policy says ALL ``*_bayesian_v1`` — using a substring match is
# fragile (we'd catch some future ``crypto_bayesian_v1`` correctly,
# but also a hypothetical ``bayesian_v1_dummy``). Be explicit instead.
BAYESIAN_FOREVER: Final[frozenset[str]] = frozenset(
    {
        "crypto_bayesian_v1",
        "equities_bayesian_v1",
        "mlb_bayesian_v1",
        "nfl_bayesian_v1",
        "nhl_bayesian_v1",
        "weather_bayesian_v1",
        "economics_bayesian_v1",
        "economics_bayesian_v2",
        "economics_bayesian_v3",
    }
)

# Age thresholds in days, per the policy.
FAILED_DELETE_AFTER_DAYS: Final[int] = 30
DEPRECATED_ARCHIVE_AFTER_DAYS: Final[int] = 90

# Keep N most-recent experimental entries per domain.
EXPERIMENTAL_KEEP_TOP_N: Final[int] = 5

RULE_NAMES: Final[tuple[str, ...]] = ("failed", "deprecated", "experimental")


@dataclass
class CandidateAction:
    """One proposed (or applied) cleanup action."""

    name: str  # registry key
    rule: str  # "failed" | "deprecated" | "experimental"
    op: str  # "archive" | "delete"
    reason: str
    dir_existed: bool = False
    applied: bool = False


@dataclass
class CleanupSummary:
    """Audit + execute outcome."""

    n_entries: int = 0
    n_protected: int = 0
    actions: list[CandidateAction] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_entries": self.n_entries,
            "n_protected": self.n_protected,
            "actions": [a.__dict__ for a in self.actions],
            "by_rule_op": {
                rule_op: sum(1 for a in self.actions if f"{a.rule}:{a.op}" == rule_op)
                for rule_op in {f"{a.rule}:{a.op}" for a in self.actions}
            },
            "n_applied": sum(1 for a in self.actions if a.applied),
            "errors": self.errors,
        }


def _parse_iso(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp; return None on missing/invalid."""
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _is_protected(name: str, entry: dict[str, Any]) -> bool:
    """``True`` iff the entry must never be touched."""
    if entry.get("status") in PROTECTED_STATUSES:
        return True
    if name in BAYESIAN_FOREVER:
        return True
    # A pre-registered challenger family's row, whatever its status (wxfreeze R2): the
    # same rule cleanup_models applies, so `--execute` never trims, archives or deletes a
    # family θ's provenance.
    if PROTECTED_FAMILY_TAGS.intersection(entry.get("tags") or []):
        return True
    # Already archived — leave alone.
    if entry.get("archived_at"):
        return True
    return False


def _classify_failed(name: str, entry: dict[str, Any], now: datetime) -> CandidateAction | None:
    if entry.get("status") != "failed":
        return None
    trained_at = _parse_iso(entry.get("trained_at"))
    if trained_at is None:
        return None
    age_days = (now - trained_at).days
    if age_days < FAILED_DELETE_AFTER_DAYS:
        return None
    return CandidateAction(
        name=name,
        rule="failed",
        op="delete",
        reason=f"status=failed, age={age_days}d (>={FAILED_DELETE_AFTER_DAYS}d threshold)",
    )


def _classify_deprecated(name: str, entry: dict[str, Any], now: datetime) -> CandidateAction | None:
    if entry.get("status") != "deprecated":
        return None
    trained_at = _parse_iso(entry.get("trained_at"))
    if trained_at is None:
        return None
    age_days = (now - trained_at).days
    if age_days < DEPRECATED_ARCHIVE_AFTER_DAYS:
        return None
    return CandidateAction(
        name=name,
        rule="deprecated",
        op="archive",
        reason=f"status=deprecated, age={age_days}d (>={DEPRECATED_ARCHIVE_AFTER_DAYS}d threshold)",
    )


def _classify_experimental_overflow(
    registry: dict[str, dict[str, Any]],
) -> list[CandidateAction]:
    """Per-domain: keep top-N experimental by trained_at; archive the rest."""
    per_domain: dict[str, list[tuple[str, datetime]]] = defaultdict(list)
    for name, entry in registry.items():
        if _is_protected(name, entry):
            continue
        if entry.get("status") != "experimental":
            continue
        trained_at = _parse_iso(entry.get("trained_at"))
        if trained_at is None:
            continue
        per_domain[entry.get("domain") or "unknown"].append((name, trained_at))

    actions: list[CandidateAction] = []
    for domain, items in per_domain.items():
        # Newest first; the first N are "keep", the rest archive.
        items.sort(key=lambda x: x[1], reverse=True)
        for name, trained_at in items[EXPERIMENTAL_KEEP_TOP_N:]:
            actions.append(
                CandidateAction(
                    name=name,
                    rule="experimental",
                    op="archive",
                    reason=(
                        f"status=experimental, domain={domain}, "
                        f"trained_at={trained_at.isoformat()} — older than "
                        f"top-{EXPERIMENTAL_KEEP_TOP_N} for domain"
                    ),
                )
            )
    return actions


def collect_actions(
    registry: dict[str, dict[str, Any]],
    *,
    rules: list[str] | None = None,
    now: datetime | None = None,
) -> list[CandidateAction]:
    """Walk the registry; return the candidate actions matching the rules.

    Pure function — no filesystem access.
    """
    rules = rules or list(RULE_NAMES)
    now = now or datetime.now(UTC)
    actions: list[CandidateAction] = []

    for name, entry in registry.items():
        if _is_protected(name, entry):
            continue
        if "failed" in rules:
            action = _classify_failed(name, entry, now)
            if action is not None:
                actions.append(action)
                continue
        if "deprecated" in rules:
            action = _classify_deprecated(name, entry, now)
            if action is not None:
                actions.append(action)
                continue

    if "experimental" in rules:
        actions.extend(_classify_experimental_overflow(registry))

    return actions


def _archive_dir(repo_root: Path) -> Path:
    return repo_root / "models" / ARCHIVE_DIRNAME


def _apply_action(
    action: CandidateAction,
    entry: dict[str, Any],
    repo_root: Path,
    now: datetime,
) -> tuple[bool, str | None]:
    """Execute one action against the filesystem + registry entry.

    Returns ``(applied, error_message)``. Mutates ``entry`` in place
    when archiving so the caller can persist the updated registry.
    """
    entry_path = entry.get("path") or str(repo_root / "models" / action.name)
    src = Path(entry_path)
    # If the registry path is absolute (production case) translate it
    # to a path within our repo_root for both safety + portability.
    if src.is_absolute():
        try:
            src = repo_root / src.relative_to(src.anchor).relative_to("home/sibyl/sibyl")
        except ValueError:
            # Path doesn't fit the gmk convention; fall back to last-segment
            src = repo_root / "models" / action.name

    action.dir_existed = src.is_dir()

    if action.op == "delete":
        if not action.dir_existed:
            return True, None  # already gone is success
        try:
            shutil.rmtree(src)
            return True, None
        except OSError as exc:
            return False, f"rmtree failed: {exc}"

    # archive
    archive_root = _archive_dir(repo_root)
    archive_root.mkdir(parents=True, exist_ok=True)
    dst = archive_root / action.name
    if not action.dir_existed:
        # Directory absent — just update the registry to reflect the
        # "would have been archived" state.
        entry["archived_at"] = now.isoformat()
        entry["archived_path"] = f"models/{ARCHIVE_DIRNAME}/{action.name}"
        return True, None
    if dst.exists():
        return False, f"archive target already exists: {dst}"
    try:
        shutil.move(str(src), str(dst))
    except OSError as exc:
        return False, f"move failed: {exc}"
    entry["archived_at"] = now.isoformat()
    entry["archived_path"] = f"models/{ARCHIVE_DIRNAME}/{action.name}"
    return True, None


def run(
    *,
    registry_path: Path = DEFAULT_REGISTRY,
    rules: list[str] | None = None,
    execute: bool = False,
    repo_root: Path | None = None,
    now: datetime | None = None,
) -> CleanupSummary:
    """Orchestrator. Returns a structured summary.

    ``repo_root`` defaults to the registry's parent's parent
    (``models/registry.json`` -> repo root).
    """
    repo_root = repo_root or registry_path.resolve().parent.parent
    now = now or datetime.now(UTC)
    summary = CleanupSummary()

    registry = json.loads(registry_path.read_text())
    summary.n_entries = len(registry)
    summary.n_protected = sum(1 for name, entry in registry.items() if _is_protected(name, entry))

    actions = collect_actions(registry, rules=rules, now=now)
    summary.actions = actions

    if not execute:
        return summary

    for action in actions:
        entry = registry.get(action.name)
        if entry is None:
            summary.errors.append({"name": action.name, "error": "missing from registry"})
            continue
        applied, err = _apply_action(action, entry, repo_root, now)
        action.applied = applied
        if err:
            summary.errors.append({"name": action.name, "error": err})

    # Persist registry updates (archived_at + archived_path).
    if any(a.applied for a in actions):
        tmp = registry_path.with_suffix(registry_path.suffix + ".tmp")
        tmp.write_text(json.dumps(registry, indent=2, sort_keys=False))
        tmp.replace(registry_path)
    return summary


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="Apply the cleanup. Without this flag, the script is a dry-run.",
    )
    p.add_argument(
        "--rules",
        nargs="+",
        choices=list(RULE_NAMES),
        default=list(RULE_NAMES),
        help="Limit to specific rules. Default: all three.",
    )
    p.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY,
        help=f"Path to the registry file. Default: {DEFAULT_REGISTRY}.",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    if not args.registry.is_file():
        logger.error("registry file not found: %s", args.registry)
        return 2

    summary = run(
        registry_path=args.registry,
        rules=args.rules,
        execute=args.execute,
    )

    # Human-readable lines first; structured JSON last so routines can
    # ``tail -1 | jq``.
    for action in summary.actions:
        prefix = "applied" if action.applied else ("would-apply" if not args.execute else "FAILED")
        print(f"{prefix:<12} {action.rule:<13} {action.op:<8} {action.name}  — {action.reason}")

    print(json.dumps(summary.to_dict(), default=str))

    # Exit non-zero if any action failed during --execute.
    if args.execute and summary.errors:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
