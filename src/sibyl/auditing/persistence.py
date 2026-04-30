"""Persistence layer for audit findings — JSON report + lessons store rows.

Two-tier:
  1. JSON report at ``reports/audit/<run_id>.json`` — canonical, full detail.
  2. Lessons rows — one summary + one per finding — so the dashboard audit
     (Phase B) can query findings via ``LessonsStore.list_recent`` and
     join on ``detail.surface``.

The lessons rows reuse ``kind="manual"`` and ``source="auto:pipeline_audit"``
to avoid an Alembic migration for the MVA. The Gold version adds an
``"audit"`` kind to ``VALID_KINDS``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding

logger = logging.getLogger(__name__)


@dataclass
class WriteResult:
    json_path: Path | None
    summary_lesson_id: int | None
    finding_lesson_ids: list[int]


def write_json_report(
    report: dict[str, Any],
    *,
    project_root: Path,
) -> Path:
    """Dump the report under ``reports/audit/<run_id>.json``.

    Path is derived from ``report["audit_run_id"]`` so re-running the
    same audit overwrites; in practice run ids are uuids so collisions
    don't happen.
    """
    out_dir = project_root / "reports" / "audit"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{report['audit_run_id']}.json"
    out.write_text(json.dumps(report, indent=2, default=str))
    logger.info("audit report written: %s", out)
    return out


def write_lessons(
    findings: list[Finding],
    *,
    audit_run_id: str,
    git_sha: str,
    json_report_path: Path,
    totals: dict[str, int],
) -> WriteResult:
    """Persist findings to the cross-side lessons store.

    Best-effort: if the store is unavailable (PG flap, etc.) the function
    returns ``WriteResult(None, None, [])`` and logs a warning. The JSON
    report on disk remains the source of truth.
    """
    try:
        from sibyl.learning.lessons import LessonsStore
    except ImportError as exc:
        logger.warning("LessonsStore unavailable, skipping persistence: %s", exc)
        return WriteResult(json_report_path, None, [])

    try:
        store = LessonsStore()
    except Exception as exc:  # noqa: BLE001
        logger.warning("LessonsStore() init failed, skipping persistence: %s", exc)
        return WriteResult(json_report_path, None, [])

    summary_id: int | None = None
    finding_ids: list[int] = []

    surfaces_failed = sorted({f.surface for f in findings if not f.ok})
    summary_text = (
        f"Pipeline audit run: "
        f"{totals.get('block_deploy', 0)} block_deploy / "
        f"{totals.get('warn', 0)} warn / "
        f"{totals.get('info', 0)} info / "
        f"{totals.get('ok', 0)} ok"
    )

    try:
        summary_id = store.write(
            source="auto:pipeline_audit",
            kind="manual",
            summary=summary_text,
            detail={
                "audit_run_id": audit_run_id,
                "git_sha": git_sha,
                "totals": totals,
                "surfaces_failed": surfaces_failed,
                "kind_namespace": "audit:summary",
            },
            domain="infra",
            links={"report_path": str(json_report_path)},
            confidence=1.0,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("audit summary lesson write failed: %s", exc)

    for finding in findings:
        if finding.ok:
            # Don't persist the OK rows by default — they're noise. The
            # JSON report on disk has them for full provenance.
            continue
        try:
            lid = store.write(
                source="auto:pipeline_audit",
                kind="manual",
                summary=f"[{finding.severity}] {finding.surface}: {finding.summary}",
                detail={
                    "audit_run_id": audit_run_id,
                    "surface": finding.surface,
                    "check_id": finding.check_id,
                    "severity": finding.severity,
                    "ok": finding.ok,
                    "expected": finding.expected,
                    "actual": finding.actual,
                    "remediation": finding.remediation,
                    "evidence": finding.detail,
                    "kind_namespace": "audit:finding",
                },
                domain="infra",
                links={"audit_run_id": audit_run_id, "report_path": str(json_report_path)},
                confidence=1.0 if finding.severity == "block_deploy" else 0.7,
            )
            finding_ids.append(lid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("audit finding lesson write failed for %s: %s", finding.check_id, exc)

    return WriteResult(json_report_path, summary_id, finding_ids)
