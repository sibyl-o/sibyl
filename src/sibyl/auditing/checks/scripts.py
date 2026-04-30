"""Shell-script audit — bash -n + pipefail/grep guard pattern.

The 2026-04-30 process-watchdog incident: a script under set -e + pipefail
hit grep returning 1 (no match) on every fire and aborted before the
state-write line. Cooldown never persisted, alerts fired every minute.

This check statically inspects every alert script for the same class of bug.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding, register_check


def _load_audit_config() -> dict[str, Any]:
    try:
        import yaml
    except ImportError:
        return {}
    p = Path("configs/audit.yml")
    if not p.is_file():
        return {}
    try:
        return yaml.safe_load(p.read_text()) or {}
    except Exception:
        return {}


def _scan_alert_scripts() -> list[Path]:
    cfg = _load_audit_config()
    glob = (cfg.get("scripts", {}) or {}).get("alert_glob") or "scripts/openclaw_alert_*.sh"
    return sorted(Path(".").glob(glob))


def _bash_n(path: Path) -> tuple[bool, str]:
    """Return (ok, error_text) — runs ``bash -n`` for syntax check."""
    try:
        result = subprocess.run(
            ["bash", "-n", str(path)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        return False, f"bash -n probe failed: {exc}"
    if result.returncode == 0:
        return True, ""
    return False, (result.stderr or result.stdout)[:500]


def _has_strict_directive(text: str) -> bool:
    return bool(re.search(r"^\s*set\s+-[a-z]*e[a-z]*[ou]?\s*pipefail", text, re.MULTILINE)) or bool(
        re.search(r"^\s*set\s+-euo\s+pipefail", text, re.MULTILINE)
    )


def _grep_pipeline_without_guard(text: str) -> list[tuple[int, str]]:
    """Find lines like ``RESULT=$(... | grep ...)`` without ``|| true`` guard.

    Heuristic: lines containing both ``|`` and ``grep`` AND no ``|| true``
    on the same physical line OR inside the surrounding subshell. False
    positives are tolerable (warn, not block_deploy) because the cost of
    investigating a false positive is much lower than missing a real one.

    Returns list of (line_number, line_content).
    """
    out: list[tuple[int, str]] = []
    lines = text.splitlines()
    for i, raw in enumerate(lines, start=1):
        line = raw.rstrip()
        # Skip comments and empty lines.
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        # Look for `| grep` patterns (pipe to grep). Skip if guard present
        # on same line OR within the next 2 lines (subshell continuation).
        if "| grep" not in line and "|grep" not in line:
            continue
        # If `|| true` or `|| echo` appears in the same line, considered guarded.
        if "|| true" in line or "|| :" in line or "|| echo" in line:
            continue
        # Multi-line subshells: peek next 3 lines for the closing `)` and `|| true`.
        lookahead = "\n".join(lines[i : i + 3])
        if "|| true" in lookahead or ") || true" in lookahead or "set +e" in lookahead:
            continue
        # Skip our own audit-helper comments
        if "shellcheck" in line:
            continue
        out.append((i, line.strip()))
    return out


@register_check(
    surface="cron/alerts",
    check_id="alert_scripts_bash_n",
    description="every scripts/openclaw_alert_*.sh parses with bash -n",
)
def check_alert_scripts_bash_n() -> Finding | list[Finding]:
    paths = _scan_alert_scripts()
    if not paths:
        return Finding(
            surface="cron/alerts",
            check_id="alert_scripts_bash_n",
            severity="warn",
            ok=False,
            summary="no scripts/openclaw_alert_*.sh found",
            expected="at least 1 alert script",
            actual="0 files matched glob",
            remediation="check glob pattern in configs/audit.yml or CWD",
        )
    findings: list[Finding] = []
    for p in paths:
        ok, err = _bash_n(p)
        if ok:
            findings.append(
                Finding(
                    surface="cron/alerts",
                    check_id=f"alert_scripts_bash_n.{p.name}",
                    severity="info",
                    ok=True,
                    summary=f"{p.name} bash -n clean",
                    actual="parsed ok",
                )
            )
        else:
            findings.append(
                Finding(
                    surface="cron/alerts",
                    check_id=f"alert_scripts_bash_n.{p.name}",
                    severity="block_deploy",
                    ok=False,
                    summary=f"{p.name} fails bash -n",
                    expected="bash -n exit 0",
                    actual=err,
                    remediation=f"fix syntax in {p}",
                )
            )
    return findings


@register_check(
    surface="cron/alerts",
    check_id="alert_scripts_strict_directive",
    description="every alert script declares set -euo pipefail",
)
def check_alert_scripts_strict() -> Finding | list[Finding]:
    paths = _scan_alert_scripts()
    findings: list[Finding] = []
    for p in paths:
        text = p.read_text(errors="replace")
        if _has_strict_directive(text):
            findings.append(
                Finding(
                    surface="cron/alerts",
                    check_id=f"alert_scripts_strict_directive.{p.name}",
                    severity="info",
                    ok=True,
                    summary=f"{p.name} has strict mode",
                )
            )
        else:
            findings.append(
                Finding(
                    surface="cron/alerts",
                    check_id=f"alert_scripts_strict_directive.{p.name}",
                    severity="warn",
                    ok=False,
                    summary=f"{p.name} missing 'set -euo pipefail'",
                    expected="set -euo pipefail near top",
                    actual="not found",
                    remediation="add `set -euo pipefail` after the shebang in " + str(p),
                )
            )
    return findings


@register_check(
    surface="cron/alerts",
    check_id="alert_scripts_grep_pipeline_guard",
    description=(
        "pipelines containing `| grep` should be guarded with `|| true` to "
        "prevent set -e + pipefail from aborting the script when grep returns "
        "1 on no-match. The 2026-04-30 process-watchdog incident: every fire "
        "silently exit-1'd before reaching state-write, alerts re-fired."
    ),
)
def check_alert_scripts_grep_guard() -> Finding | list[Finding]:
    paths = _scan_alert_scripts()
    findings: list[Finding] = []
    for p in paths:
        text = p.read_text(errors="replace")
        if not _has_strict_directive(text):
            # If the script doesn't use pipefail, grep-no-match isn't a problem.
            continue
        offending = _grep_pipeline_without_guard(text)
        if not offending:
            findings.append(
                Finding(
                    surface="cron/alerts",
                    check_id=f"alert_scripts_grep_pipeline_guard.{p.name}",
                    severity="info",
                    ok=True,
                    summary=f"{p.name} no unguarded grep pipelines",
                )
            )
        else:
            sample = "; ".join(f"L{ln}: {txt[:80]}" for ln, txt in offending[:3])
            findings.append(
                Finding(
                    surface="cron/alerts",
                    check_id=f"alert_scripts_grep_pipeline_guard.{p.name}",
                    severity="warn",
                    ok=False,
                    summary=f"{p.name}: {len(offending)} potentially-unguarded grep pipeline(s)",
                    expected="every grep-tail pipeline ends with || true / || : / || echo",
                    actual=sample,
                    detail={"line_numbers": [ln for ln, _ in offending]},
                    remediation=(
                        "wrap the assignment with `|| true`: e.g. "
                        "`X=$(... | grep ... | awk ...) || true`. See commit "
                        "06efccf1 for the fix template."
                    ),
                )
            )
    return findings
