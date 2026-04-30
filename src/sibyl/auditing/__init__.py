"""Sibyl × OpenClaw pipeline audit framework.

Runnable health audit that targets the failure modes seen in the last 14
days of bug fixes (shell-script aborts, config drift, NameErrors that get
swallowed by ``except Exception``). Each check is independent + returns a
:class:`Finding`; the runner aggregates findings into a JSON report and
persists them to the cross-side ``lessons`` store so the dashboard audit
(Phase B) can consume them.

Entry point: ``uv run sibyl audit pipeline``.
"""

from sibyl.auditing.framework import (
    AuditRunner,
    Check,
    Finding,
    Severity,
    register_check,
    registered_checks,
)

__all__ = [
    "AuditRunner",
    "Check",
    "Finding",
    "Severity",
    "register_check",
    "registered_checks",
]
