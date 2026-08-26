"""Launch-site checks — every ``systemd-run`` in the tree carries a contract.

A detector launched without ``SuccessExitStatus`` has its verdict rendered as a
crash. That cost three real RSI verdicts: a canary ``HALT``, a ``TERMINAL``
derivation, and very nearly a third — the A7 freeze record's own
machine-generated, panel-reviewed, operator-signed launch command omitted the
property and was caught by hand at the checkpoint.

The lint lives in :mod:`sibyl.monitoring.exit_contract`; this module is the CI
surface for it. It deliberately scans **documents as well as code** — freeze
records, runbooks, plans — because a recorded command IS a launch site: someone
copy-pastes it, or a driver executes it as signed.

Severity is ``warn``, not ``block_deploy``. A missed launch site is a latent
risk rather than an outage, and the framework's ``warn_delta`` machinery alerts
on NEW ``surface::check_id`` signatures without re-announcing standing ones. The
repo is clean at time of writing (0 sites across 23 files containing
``systemd-run``), so this is a real gate rather than a permanent WARN — which
matters, because a control that fires forever trains the reader to ignore it.
"""

from __future__ import annotations

from pathlib import Path

from sibyl.auditing.framework import Finding, register_check
from sibyl.monitoring.exit_contract import (
    DETECTED_EXIT_CODE,
    LaunchFinding,
    lint_launch_text,
)

#: Suffixes worth scanning. Documents are included on purpose — see the module
#: docstring; the A7 defect lived in a ``.md`` file.
_SCANNED_SUFFIXES = frozenset({".md", ".sh", ".py", ".service", ".timer", ".toml", ".yml", ".yaml"})

#: Directories that are not ours to police. Scanning ``.git`` would report on
#: packed blobs; a dependency's own docs are not our launch sites.
_SKIPPED_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache"})


def scan_repo_launch_sites(root: Path) -> list[LaunchFinding]:
    """Return every unprotected ``systemd-run`` launch site under *root*."""
    findings: list[LaunchFinding] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in _SCANNED_SUFFIXES:
            continue
        if any(part in _SKIPPED_DIRS for part in path.parts):
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue  # unreadable is not "unprotected" — do not invent a finding
        if "systemd-run" not in text:
            continue  # cheap pre-filter; the lint is the authority
        findings.extend(lint_launch_text(text, source=str(path.relative_to(root))))
    return findings


def _repo_root() -> Path:
    """This file is ``src/sibyl/auditing/checks/exit_contract.py`` — four up."""
    return Path(__file__).resolve().parents[4]


@register_check(
    "repo/launch-sites",
    "exit_contract_launch_sites",
    description="every systemd-run launch declares an exit contract or an explicit opt-out",
)
def check_launch_sites(root: Path | None = None) -> Finding:
    """Assert no ``systemd-run`` launch site is missing its exit contract."""
    scan_root = _repo_root() if root is None else root
    found = scan_repo_launch_sites(scan_root)
    sites = [f"{f.source}:{f.line}" for f in found]
    return Finding(
        surface="repo/launch-sites",
        check_id="exit_contract_launch_sites",
        severity="warn",
        ok=not found,
        summary=(
            "all systemd-run launch sites declare an exit contract"
            if not found
            else f"{len(found)} systemd-run launch site(s) missing an exit contract"
        ),
        expected="0 unprotected launch sites",
        actual=f"{len(found)} unprotected: {', '.join(sites)}" if sites else "0 unprotected",
        detail={"sites": sites, "detected_exit_code": DETECTED_EXIT_CODE},
        remediation=(
            "Build the launch with sibyl.monitoring.exit_contract.build_launch_argv "
            "(or render_launch_block for a document). If the job is not a detector, "
            "declare 'sibyl: no-exit-contract' on the line above; if the command is a "
            "signed historical record, 'sibyl: exit-contract-superseded'."
        ),
    )
