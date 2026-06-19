"""New-WARN delta for the weekly pipeline audit.

The pipeline audit (``sibyl audit pipeline``) writes ~20-30 findings per run; the
non-``block_deploy`` WARN findings land in the lessons store (queryable by the
dashboard / Synthesis page) but **nothing proactively pings the operator** — only
``block_deploy`` fires Telegram (deploy/claude-routines/15-pipeline-audit.sh). So a
new flywheel regression (rec-queue frozen, promotion stalled, a dead-constant IC)
is detectable but silent until someone goes looking.

This module computes the set of WARN findings that are **new since the last run** so
the routine can alert on just those — not re-announce the same standing WARNs every
week. State is a tiny sidecar of seen signatures (mirroring the schema-drift snapshot
in ``checks/dashboard.py``); all of it is pure + side-effect-light so the CLI wrapper
can stay fail-open.

Signature = ``surface::check_id`` — the stable identity of a Finding. ``summary`` /
``actual`` / ``detail`` and the report's uuid ``audit_run_id`` are deliberately
excluded: they carry timestamps and counts that would make the same logical WARN look
new every week.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_DEFAULT_SEEN_REL = ("data", "audit_warn_seen.json")
_SEEN_ENV = "SIBYL_AUDIT_WARN_SEEN"


def warn_signatures(report: Mapping[str, Any]) -> set[str]:
    """Stable ``surface::check_id`` signatures of the report's non-ok WARN findings.

    Excludes ``ok=True`` findings (passing checks carry an ``info`` severity but are
    not problems) and auditor self-bug rows (``detail.check_error`` — emitted when a
    check itself throws, framework.py), which are noise, not flywheel findings.
    """
    sigs: set[str] = set()
    for finding in report.get("findings", []):
        if not isinstance(finding, Mapping):
            continue
        if finding.get("ok"):
            continue
        if finding.get("severity") != "warn":
            continue
        detail = finding.get("detail")
        if isinstance(detail, Mapping) and detail.get("check_error"):
            continue
        surface = str(finding.get("surface", ""))
        check_id = str(finding.get("check_id", ""))
        sigs.add(f"{surface}::{check_id}")
    return sigs


def compute_new(current: set[str], prior: set[str]) -> set[str]:
    """WARN signatures present now but not in the last-seen baseline."""
    return current - prior


# ---------------------------------------------------------------------------
# Report location
# ---------------------------------------------------------------------------


def latest_report_path(project_root: Path) -> Path | None:
    """Newest ``reports/audit/*.json`` by mtime, or None if none exist."""
    audit_dir = project_root / "reports" / "audit"
    if not audit_dir.is_dir():
        return None
    reports = list(audit_dir.glob("*.json"))
    if not reports:
        return None
    return max(reports, key=lambda p: p.stat().st_mtime)


def load_report(path: Path) -> dict[str, Any] | None:
    """Load a JSON audit report; None on missing/corrupt (caller stays fail-open)."""
    try:
        data = json.loads(path.read_text())
    except Exception:
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Last-seen sidecar (atomic, fail-soft)
# ---------------------------------------------------------------------------


def seen_path(project_root: Path, override: Path | None = None) -> Path:
    """Resolve the sidecar path: explicit override → ``$SIBYL_AUDIT_WARN_SEEN`` → default."""
    if override is not None:
        return Path(override)
    env = os.environ.get(_SEEN_ENV)
    if env:
        return Path(env)
    return project_root.joinpath(*_DEFAULT_SEEN_REL)


def load_seen(path: Path) -> set[str] | None:
    """Last-seen signatures, or **None** when no valid baseline exists.

    None (file absent *or* corrupt/wrong-shape) signals *bootstrap* — the caller must
    write the baseline without alerting, so a first run never pages all standing
    WARNs. A present-but-empty baseline (``sigs: []``) returns ``set()``, which is a
    real "last run had zero WARNs" state, NOT bootstrap.
    """
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("sigs"), list):
        return None
    return {s for s in data["sigs"] if isinstance(s, str)}


def save_seen(path: Path, sigs: set[str]) -> None:
    """Atomically persist the current signature set as the new baseline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"sigs": sorted(sigs), "updated_at": datetime.now(UTC).isoformat()}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Alert rendering
# ---------------------------------------------------------------------------


def format_warn_message(report: Mapping[str, Any], new_sigs: set[str], *, cap: int = 10) -> str:
    """Compact multi-line Slack body listing the new WARN findings.

    Findings go in the message BODY (newline-joined) — not in webhook ``details`` —
    because the Slack formatter renders each ``details`` key on its own line and the
    dedup hash only sees ``message[:200]``. Caps the list at ``cap`` with a
    ``(+N more)`` line so the body and dedup hash stay bounded.
    """
    # Mirror warn_signatures' filter so an ok=True (info) finding sharing a
    # surface::check_id can't shadow the WARN's summary with an empty one.
    by_sig: dict[str, Mapping[str, Any]] = {}
    for finding in report.get("findings", []):
        if not isinstance(finding, Mapping):
            continue
        if finding.get("ok") or finding.get("severity") != "warn":
            continue
        sig = f"{finding.get('surface', '')}::{finding.get('check_id', '')}"
        by_sig[sig] = finding

    n = len(new_sigs)
    lines = [f"Weekly pipeline audit: {n} new WARN finding(s) since last run:"]
    for sig in sorted(new_sigs)[:cap]:
        summary = str(by_sig.get(sig, {}).get("summary", "")).strip()
        lines.append(f"- {sig} — {summary}" if summary else f"- {sig}")
    if n > cap:
        lines.append(f"(+{n - cap} more)")
    return "\n".join(lines)
