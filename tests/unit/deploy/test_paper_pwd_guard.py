"""All paper-trader services must have the postmortem #14 pwd guard.

Postmortem 2026-05-13 finding #14 (zombie process detector): paper-trader
services running from a stale install path (e.g. ``/opt/sibyl/current/``
left over from a defunct deployment) survived multiple reboots and were
the actual root cause of the 2026-05-13 outage's flickering kill switch.

The mitigation is an ``ExecStartPre`` guard that checks ``$PWD`` against
``/home/sibyl/sibyl/`` and refuses to start if mismatched. 27 of 30
paper-trader units had this guard at session 2026-05-22; the remaining
3 (paper-ibkr-dx, paper-kalshi-dx, paper-killswitch-reset) are added by
this PR.

This test enforces the invariant going forward — any new
``sibyl-paper-*.service`` without the guard fails CI.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _paper_service_files() -> list[Path]:
    out: list[Path] = []
    for scope in ("systemd", "systemd-user"):
        scope_dir = _REPO_ROOT / "deploy" / scope
        if not scope_dir.exists():
            continue
        out.extend(sorted(scope_dir.glob("sibyl-paper-*.service")))
    return out


def _has_pwd_guard(content: str) -> bool:
    """Two accepted signatures: ``ZOMBIE GUARD`` marker, or the test
    ``"$$PWD" = /home/sibyl/sibyl``."""
    return "ZOMBIE GUARD" in content or '"$$PWD" = /home/sibyl/sibyl' in content


@pytest.mark.parametrize(
    "service_path",
    _paper_service_files(),
    ids=lambda p: p.name,
)
def test_paper_service_has_pwd_guard(service_path: Path) -> None:
    content = service_path.read_text()
    assert _has_pwd_guard(content), (
        f"{service_path.name} is missing the ExecStartPre pwd-guard "
        f"line. Add: ExecStartPre=/bin/sh -c '[ \"$$PWD\" = "
        f"/home/sibyl/sibyl ] || {{ echo \"ZOMBIE GUARD: ...\"; exit 1; }}'"
    )


def test_coverage_is_total() -> None:
    """Sanity: guards against vacuous pass if the glob breaks."""
    services = _paper_service_files()
    assert len(services) >= 20, (
        f"Expected ≥20 paper-trader services across both scopes, "
        f"found {len(services)}. Glob may be broken."
    )
