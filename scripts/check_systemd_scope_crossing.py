#!/usr/bin/env python3
"""Lint: systemd units must not reference units in the other manager scope.

systemd's *system* manager and each *user* manager are entirely separate
namespaces. A ``deploy/systemd/`` (system-scope) unit that names a
``deploy/systemd-user/`` (user-scope) unit in a dependency/ordering directive
— ``After=``, ``Wants=``, ``Requires=``, ``WantedBy=`` … — does NOT order
against or pull in that user unit. The system manager just treats the name as
an as-yet-unknown unit: a silent no-op for ordering directives, and a load
failure only for the strict ``Requires=``/``Requisite=`` family. Either way the
intended dependency is silently lost. The same trap fires in reverse when a
user unit names a system-scope unit (e.g. ``After=ibgateway.service`` from a
``--user`` service).

This is the same class of foot-gun behind the 2026-05-21 unit-drift cleanup
(``docs/runbooks/unit-drift-cleanup.md``): services drifting between scopes
leave dangling cross-scope edges that look wired but aren't.

This guard reads every unit under ``deploy/systemd`` and ``deploy/systemd-user``
and flags any dependency reference that resolves *only* in the opposite scope's
repo directory. References to a unit present in the *same* scope, or absent from
both repo dirs (systemd built-ins like ``network-online.target`` / host-provided
units), are left alone — only an unambiguous cross-scope crossing is reported.

Exemption: when a cross-scope reference is deliberate, annotate the directive
with ``# allow-cross-scope: <reason>`` on the line immediately above it.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# Unit-file extensions systemd recognizes.
UNIT_SUFFIXES = {
    ".service",
    ".socket",
    ".target",
    ".timer",
    ".path",
    ".mount",
    ".automount",
    ".swap",
    ".slice",
    ".device",
    ".scope",
}

# Directives whose value is a space-separated list of *other* unit names.
DEP_DIRECTIVES = (
    "After",
    "Before",
    "Requires",
    "Requisite",
    "Wants",
    "BindsTo",
    "PartOf",
    "Upholds",
    "Conflicts",
    "WantedBy",
    "RequiredBy",
    "Also",
    "OnFailure",
    "OnSuccess",
    "JoinsNamespaceOf",
    "PropagatesReloadTo",
    "ReloadPropagatedFrom",
    "PropagatesStopTo",
    "StopPropagatedFrom",
)

_DIRECTIVE_RE = re.compile(r"^(" + "|".join(DEP_DIRECTIVES) + r")=(.*)$")
_EXEMPT_RE = re.compile(r"^#\s*allow-cross-scope:")


def collect_unit_names(directory: Path) -> set[str]:
    """Return the set of unit file names (e.g. ``foo.service``) in ``directory``."""
    if not directory.is_dir():
        return set()
    return {
        p.name for p in directory.iterdir() if p.is_file() and p.suffix in UNIT_SUFFIXES
    }


def parse_unit_references(text: str) -> list[tuple[int, str, str, bool]]:
    """Parse dependency references from one unit file.

    Returns ``(lineno, directive, referenced_unit, exempt)`` tuples — one per
    referenced unit name (a single directive line may list several). ``exempt``
    is True when the line directly above carries an ``# allow-cross-scope:``
    annotation.
    """
    refs: list[tuple[int, str, str, bool]] = []
    lines = text.splitlines()
    for i, raw in enumerate(lines):
        m = _DIRECTIVE_RE.match(raw.strip())
        if not m:
            continue
        directive = m.group(1)
        exempt = i > 0 and bool(_EXEMPT_RE.match(lines[i - 1].strip()))
        for name in m.group(2).split():
            refs.append((i + 1, directive, name, exempt))
    return refs


def find_crossings(
    unit_dir: Path,
    own_names: set[str],
    other_names: set[str],
    scope_label: str,
    other_label: str,
    rel_root: Path,
) -> list[str]:
    """Return human-readable crossing messages for every unit under ``unit_dir``."""
    violations: list[str] = []
    if not unit_dir.is_dir():
        return violations
    for path in sorted(unit_dir.iterdir()):
        if not (path.is_file() and path.suffix in UNIT_SUFFIXES):
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, directive, name, exempt in parse_unit_references(text):
            if exempt:
                continue
            if name in own_names:
                continue  # resolves within the same scope — fine
            if name not in other_names:
                continue  # systemd built-in or host-provided — out of scope
            rel = path.relative_to(rel_root)
            violations.append(
                f"{rel}:{lineno}: {scope_label}-scope unit references {other_label}-scope "
                f"unit via {directive}={name} — cross-manager references are silently lost. "
                "Move the unit to a single scope or add `# allow-cross-scope: <reason>` above "
                "the directive."
            )
    return violations


def scan(deploy_dir: Path) -> list[str]:
    """Scan ``deploy/systemd`` and ``deploy/systemd-user`` for cross-scope references."""
    system_dir = deploy_dir / "systemd"
    user_dir = deploy_dir / "systemd-user"
    system_names = collect_unit_names(system_dir)
    user_names = collect_unit_names(user_dir)
    rel_root = deploy_dir.parent
    violations: list[str] = []
    violations += find_crossings(
        system_dir, system_names, user_names, "system", "user", rel_root
    )
    violations += find_crossings(
        user_dir, user_names, system_names, "user", "system", rel_root
    )
    return violations


def main(argv: list[str]) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    deploy_dir = repo_root / "deploy"
    if not (deploy_dir / "systemd").is_dir() and not (deploy_dir / "systemd-user").is_dir():
        print("check-systemd-scope-crossing: no deploy/systemd[-user] dirs found")
        return 0

    violations = scan(deploy_dir)
    if violations:
        print("check-systemd-scope-crossing: cross-scope references found:", file=sys.stderr)
        for v in violations:
            print(f"  {v}", file=sys.stderr)
        print("", file=sys.stderr)
        print(
            "systemd's system and per-user managers are separate namespaces; a directive "
            "naming a unit in the other scope never resolves. Fix by canonicalizing the unit "
            "to one scope, or annotate intentional crossings:",
            file=sys.stderr,
        )
        print("  # allow-cross-scope: <reason>", file=sys.stderr)
        print("  After=some-other-scope.service", file=sys.stderr)
        return 1

    print("check-systemd-scope-crossing: no cross-scope references ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
