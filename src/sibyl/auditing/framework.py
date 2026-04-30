"""Audit-framework primitives — Finding, Check, AuditRunner, register_check.

Each Check is a pure function ``() -> Finding`` (or list of Findings).
Checks are registered into a module-level registry; the runner iterates
them, captures exceptions as ``error`` findings (so a buggy check doesn't
mask the rest), and returns the full list.

Severity is intentionally a str enum rather than a Python ``enum.Enum``
because findings serialize through JSON + into ``lessons.detail`` JSONB,
and a plain string survives round-trip without registry coupling.
"""

from __future__ import annotations

import logging
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

logger = logging.getLogger(__name__)

Severity = Literal["block_deploy", "warn", "info"]
SEVERITY_RANK: dict[str, int] = {"block_deploy": 3, "warn": 2, "info": 1}


@dataclass(frozen=True)
class Finding:
    """One audit assertion result.

    ``ok=True`` means the assertion held; ``ok=False`` means it failed
    and ``severity`` indicates how loudly to escalate. ``expected``/
    ``actual`` capture the comparison so the operator can see the
    deviation without re-running the check. ``remediation`` is the
    one-sentence verb for what to do.
    """

    surface: str
    check_id: str
    severity: Severity
    ok: bool
    summary: str
    expected: str = ""
    actual: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    remediation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface": self.surface,
            "check_id": self.check_id,
            "severity": self.severity,
            "ok": self.ok,
            "summary": self.summary,
            "expected": self.expected,
            "actual": self.actual,
            "detail": self.detail,
            "remediation": self.remediation,
        }


CheckFn = Callable[[], "Finding | list[Finding]"]


@dataclass
class Check:
    """A registered audit check."""

    surface: str
    check_id: str
    fn: CheckFn
    description: str = ""

    def __post_init__(self) -> None:
        if "/" not in self.surface:
            raise ValueError(f"surface should be 'category/specific' format, got {self.surface!r}")


_REGISTRY: list[Check] = []


def register_check(
    surface: str,
    check_id: str,
    *,
    description: str = "",
) -> Callable[[CheckFn], CheckFn]:
    """Decorator: register a check in the module-level registry.

    Usage::

        @register_check("config/openclaw.json", "openclaw_model_primary",
                        description="model.primary uses claude-cli not anthropic")
        def check_openclaw_model() -> Finding:
            ...
    """

    def _wrap(fn: CheckFn) -> CheckFn:
        _REGISTRY.append(Check(surface=surface, check_id=check_id, fn=fn, description=description))
        return fn

    return _wrap


def registered_checks(surface_filter: str | None = None) -> list[Check]:
    """Return registered checks, optionally filtered by surface prefix."""
    if surface_filter is None:
        return list(_REGISTRY)
    return [c for c in _REGISTRY if c.surface.startswith(surface_filter)]


@dataclass
class AuditRunner:
    """Iterate registered checks, collect findings, never crash."""

    surface_filter: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    findings: list[Finding] = field(default_factory=list)

    def run(self) -> list[Finding]:
        """Execute every registered check, capture results + exceptions."""
        checks = registered_checks(self.surface_filter)
        logger.info("audit run %s starting: %d checks", self.run_id, len(checks))
        for check in checks:
            t0 = time.monotonic()
            try:
                result = check.fn()
            except Exception as exc:  # noqa: BLE001 — buggy check shouldn't kill the run
                tb = traceback.format_exc(limit=5)
                self.findings.append(
                    Finding(
                        surface=check.surface,
                        check_id=check.check_id,
                        severity="warn",
                        ok=False,
                        summary=f"check raised {type(exc).__name__}: {exc}",
                        actual=tb[:1000],
                        remediation=(
                            "fix the check itself; this is an auditor bug, not a system bug"
                        ),
                        detail={"check_error": True},
                    )
                )
                logger.warning("audit check %s raised: %s", check.check_id, exc)
                continue
            duration_ms = (time.monotonic() - t0) * 1000
            logger.debug("audit check %s done in %.0fms", check.check_id, duration_ms)
            if isinstance(result, Finding):
                self.findings.append(result)
            else:
                self.findings.extend(result)
        return self.findings

    def totals(self) -> dict[str, int]:
        """Count findings by severity. Includes ``ok`` for the all-green case."""
        out = {"ok": 0, "info": 0, "warn": 0, "block_deploy": 0}
        for f in self.findings:
            if f.ok:
                out["ok"] += 1
            else:
                out[f.severity] = out.get(f.severity, 0) + 1
        return out

    def block_deploy_count(self) -> int:
        return sum(1 for f in self.findings if not f.ok and f.severity == "block_deploy")

    def to_report(self, *, git_sha: str = "") -> dict[str, Any]:
        """Structured JSON report — what gets dumped to reports/audit/<id>.json."""
        return {
            "audit_run_id": self.run_id,
            "started_at": self.started_at.isoformat(),
            "completed_at": datetime.now(UTC).isoformat(),
            "git_sha": git_sha,
            "surface_filter": self.surface_filter,
            "totals": self.totals(),
            "findings": [f.to_dict() for f in self.findings],
        }
