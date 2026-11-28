"""Every `%` in a deployed unit file is either `%%` or a specifier we mean.

systemd expands `%X` specifiers on almost every directive, shell snippets
included, BEFORE the shell sees them. `date -u +%u` became `date -u +sibyl`
(`%u` is the user name), so `sibyl-ibgateway-pre-restart.service`'s Saturday
guard read `[ "sibyl" -ne 6 ]` and skipped the restart every day; `printf "%s"`
in the festina scoring units printed the user's SHELL (`%s`). A literal percent
must be written `%%`.

The allowlist is the specifiers this repo uses on purpose. Adding one is a
deliberate edit here, which is the point: a shell `%` cannot slip in unnoticed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIRS = (REPO_ROOT / "deploy" / "systemd", REPO_ROOT / "deploy" / "systemd-user")
UNIT_SUFFIXES = (".service", ".timer", ".socket", ".path", ".target", ".mount")

# %h home, %i/%I instance, %n/%N unit name, %t runtime dir.
ALLOWED_SPECIFIERS = frozenset("hiInNt")

# Resource-control settings take a bare percentage and are parsed WITHOUT
# specifier expansion (`CPUQuota=50%` is right; `50%%` would not parse).
_NO_SPECIFIER_KEYS = re.compile(r"^(CPUQuota|Memory[A-Za-z]*|TasksMax|ManagedOOM[A-Za-z]*)\s*=")


def _unit_files() -> list[Path]:
    files: list[Path] = []
    for d in UNIT_DIRS:
        files.extend(p for p in d.iterdir() if p.is_file() and p.suffix in UNIT_SUFFIXES)
        files.extend(d.glob("*.d/*.conf"))
    return sorted(files)


def unescaped_specifiers(line: str) -> list[str]:
    """The `%X` tokens on a directive line that are neither `%%` nor allowed."""
    bad: list[str] = []
    i = 0
    while (j := line.find("%", i)) >= 0:
        nxt = line[j + 1 : j + 2]
        if nxt == "%":
            i = j + 2
            continue
        if nxt not in ALLOWED_SPECIFIERS:
            bad.append("%" + nxt)
        i = j + 1
    return bad


def test_scanner_reads_escapes_and_specifiers() -> None:
    assert unescaped_specifiers("ExecCondition=/usr/bin/bash -c '[ \"$(date -u +%u)\" -ne 6 ]'") == [
        "%u"
    ]
    assert unescaped_specifiers("ExecCondition=/usr/bin/bash -c '[ \"$(date -u +%%u)\" ]'") == []
    assert unescaped_specifiers("WorkingDirectory=%h/sibyl %i %N") == []
    assert unescaped_specifiers("Description=over 80% full") == ["% "]
    assert unescaped_specifiers("x=100%") == ["%"]


@pytest.mark.parametrize("unit", _unit_files(), ids=lambda p: f"{p.parent.name}/{p.name}")
def test_unit_file_has_no_unescaped_percent(unit: Path) -> None:
    offenders = []
    for n, raw in enumerate(unit.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(("#", ";")) or _NO_SPECIFIER_KEYS.match(line):
            continue
        bad = unescaped_specifiers(line)
        if bad:
            offenders.append(f"line {n}: {', '.join(bad)}: {line[:120]}")
    assert not offenders, (
        f"{unit.name}: write a literal percent as %% (systemd expands %X first):\n"
        + "\n".join(offenders)
    )


def test_coverage_is_not_vacuous() -> None:
    assert len(_unit_files()) > 300
