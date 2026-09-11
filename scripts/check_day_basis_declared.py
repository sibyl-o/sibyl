#!/usr/bin/env python3
"""Every OCaml DX book must DECLARE ``risk.day_basis`` — in the config its unit really names.

ADR-029 companion gate. The failure this exists to stop is a CONFIG TWIN, not a
code defect: PR #2163 added ``day_basis`` to four DX configs, and
``sibyl-dx-paper`` went on running on UTC for a day afterwards because its
``ExecStart`` names ``configs/paper_alpaca_delta_hedge.toml`` — a fifth file
nobody looked at. Measured on gmk 2026-09-11 11:03:37 EDT, that book's own log::

    kill_switch: this book declares no risk.day_basis, so its daily-loss budget
    runs on UTC -- which rolls at 20:00 America/New_York, mid-session for any US
    venue.

Why this check resolves ``ExecStart`` instead of globbing ``configs/``:

* ``configs/`` holds twins. ``configs/paper_alpaca_delta_hedge.toml`` and
  ``ocaml/configs/paper_alpaca_delta_hedge.toml`` are two files with one name,
  and only ``ExecStart`` says which one a book loads. A glob-and-assert check
  passes on the file it happened to read, which is worse than no check — it
  reports a book as guarded while the book runs on UTC. So every judgement this
  script prints carries the resolved path it read, and ``--json`` emits it too.
* ``systemctl cat`` is not what runs either, but the unit FILES under
  ``deploy/`` are what a merge changes, so the repo is the right oracle for a
  pre-merge gate. The live host is the oracle for drift; see "Not covered".

Why only the OCaml books, and not every ``configs/paper_*.toml``:

  The two engines resolve the basis differently, and only one of them can fail
  open.

  * Python (``cli/factory.py`` -> ``RiskManager`` -> ``KillSwitch``) passes the
    book's ``domain``. An undeclared ``day_basis`` falls back to
    ``_DOMAIN_BASIS`` in ``src/sibyl/risk/kill_switch.py``, and a domain with no
    entry there RAISES rather than defaulting. A Python book that omits the key
    is therefore CORRECT, not undeclared — requiring it of the ~45 configs with
    a ``[risk]`` section would be noise that trains readers to ignore this gate.
  * OCaml (``ocaml/bin/main.ml`` -> ``Civil.of_declared``) has no domain to
    derive from: the engine runs four venues off one binary. An empty
    declaration seats the book on ``INTERNAL_UTC`` and warns on stderr — it
    starts. That warning is the only signal, it scrolls past in a journal, and a
    book on the wrong daily-loss day looks completely healthy. This is the
    fail-open half, so this is the half the gate covers.

What counts as "a config a unit names": the ``-config`` argument (ONE dash — the
OCaml flag; the Python CLI's ``--config`` is a different engine and is not
matched) of any ``ExecStart`` whose executable is the DX engine ``main.exe``.
Template units are expanded over the glob their ``%i`` can match, because
``sibyl-strat@iron_condor`` is a book an operator can start today and it would
start on UTC.

Not covered, deliberately, and reported rather than skipped:

  A config outside the repo cannot be read here. Those units are listed in
  ``_OFF_REPO_UNITS`` with the path they must still name, when a human last read
  the file on the host, and what was found. The entry is a PREDICATE, not a
  reason string: the check fails if the unit stops naming that exact path (the
  file moved, and the recorded reading is now about the wrong file) or if the
  host reading has gone stale past its recorded expiry. An off-repo unit absent
  from the table fails too, so the next one cannot arrive silently.

Usage::

    python scripts/check_day_basis_declared.py          # exit 1 on any violation
    python scripts/check_day_basis_declared.py --json   # machine-readable
    python scripts/check_day_basis_declared.py --quiet  # violations only

Runs in ``just pre-push`` and CI ``test.yml`` lint.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: The basis names ``Sibyl_risk.Civil.of_name`` resolves (ocaml/lib/risk/civil.ml).
#: A name outside this set raises at book startup via ``of_name_exn``; catching it
#: here turns a crash-on-deploy into a red CI line.
VALID_BASES: frozenset[str] = frozenset(
    {"KALSHI_ET", "NYSE_SESSION", "CME_TRADE_DATE", "VENUE_UTC", "INTERNAL_UTC"}
)

#: The DX engine's executable. A unit whose ExecStart runs this binary gets its
#: basis from `risk.day_basis` alone — there is no domain fallback behind it.
_OCAML_ENGINE = "main.exe"

#: ``-config <path>`` / ``-config=<path>``. The negative lookbehind is the whole
#: point: ``--config`` is the PYTHON cli's flag, and matching it would drag ~40
#: Python books into a gate whose premise is false for them.
_CONFIG_ARG = re.compile(r"(?<!-)-config[= ]+(\S+)")

_EXEC_LINE = re.compile(r"^\s*ExecStart\s*=")

#: systemd specifiers we can resolve. ``%i`` is the instance name, which for a
#: template unit is exactly the varying part of the config filename.
_INSTANCE_SPECIFIER = re.compile(r"%[iI]")
#: Any OTHER specifier leaves a path we cannot resolve to real bytes.
_ANY_SPECIFIER = re.compile(r"%[a-zA-Z]")


@dataclass(frozen=True)
class OffRepoUnit:
    """A DX unit whose config lives outside the repo, with its host reading recorded.

    ``path`` is the predicate: the unit must still name this exact file. If the
    ExecStart moves — including moving INTO the repo, where it becomes checkable
    — the recorded reading describes a file that is no longer the one that runs,
    and the entry fails rather than vouching for it.

    ``expires`` is the second half. A reading of a file on a host is a fact with
    an age; past this date the check fails and asks for a fresh one, because
    "somebody looked once" is not a guard.
    """

    path: str
    read_on_host_utc: str
    finding: str
    expires: str


#: Keyed by unit filename. Every entry here was read over read-only ssh, and the
#: finding is quoted from that reading.
_OFF_REPO_UNITS: dict[str, OffRepoUnit] = {
    "sibyl-dx-live.service": OffRepoUnit(
        path="/etc/sibyl/dx-live.toml",
        read_on_host_utc="2026-09-11",
        finding=(
            "file ABSENT on gmk: `ls -la /etc/sibyl/dx-live.toml` -> "
            "'No such file or directory'. The unit is ActiveState=inactive "
            "SubState=dead and its own Description says DEPRECATED (ADR-002), so "
            "no live book is running on an undeclared basis through it. It could "
            "not start if enabled: the engine has no config to read."
        ),
        expires="2027-03-31",
    ),
}


@dataclass
class Judgement:
    """One (unit, config) pair and what reading that config actually showed."""

    unit: str
    scope: str
    config_named: str
    config_read: str | None
    status: str
    detail: str
    basis: str | None = None
    via_template: bool = False

    #: Statuses that are NOT violations. ``off_repo_recorded`` passes because the
    #: file was read on the host and the reading is still in date — it is a
    #: recorded fact, not an unchecked one, and every other ``off_repo_*`` status
    #: fails. Spelled as a set rather than ``status == "ok"`` because the earlier
    #: form silently sorted every recorded off-repo unit into the FAIL list.
    _PASSING = frozenset({"ok", "off_repo_recorded"})

    @property
    def ok(self) -> bool:
        return self.status in self._PASSING

    def as_row(self) -> dict[str, object]:
        return {
            "unit": self.unit,
            "scope": self.scope,
            "config_named": self.config_named,
            "config_read": self.config_read,
            "status": self.status,
            "basis": self.basis,
            "via_template": self.via_template,
            "detail": self.detail,
        }


@dataclass
class Report:
    judgements: list[Judgement] = field(default_factory=list)
    off_repo: list[Judgement] = field(default_factory=list)

    @property
    def violations(self) -> list[Judgement]:
        return [j for j in self.judgements + self.off_repo if not j.ok]


def tracked_unit_files(root: Path) -> list[Path]:
    """Tracked ``deploy/systemd*/**/*.service`` files.

    git-tracked rather than rglob, for ``gen_module_map.py``'s reason: an rglob
    makes the answer depend on whether the workspace happens to be clean, so a
    stray unit file in an operator's tree changes the gate's verdict.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "deploy"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    paths: list[Path] = []
    for line in out.splitlines():
        rel = Path(line.strip())
        if rel.suffix != ".service" or len(rel.parts) < 2:
            continue
        if not rel.parts[1].startswith("systemd"):
            continue
        paths.append(root / rel)
    return sorted(paths)


def exec_start_text(unit_text: str) -> str:
    """Every ``ExecStart=`` value, backslash continuations joined onto one line.

    ``ExecStartPre``/``ExecStartPost`` are deliberately NOT joined in:
    ``sibyl-dx-kernel.service`` has an ``ExecStartPre=/usr/bin/test -x .../main.exe``
    that mentions the engine without running a book, and treating that as a book
    would put a config-less unit into the report as a phantom violation.
    """
    lines = unit_text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _EXEC_LINE.match(line):
            buf = line.split("=", 1)[1]
            while buf.rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                buf = buf.rstrip()[:-1] + " " + lines[i].strip()
            out.append(buf.strip())
        i += 1
    return "\n".join(out)


def runs_ocaml_engine(exec_text: str) -> bool:
    """True when an ExecStart's executable is the DX engine."""
    return _OCAML_ENGINE in exec_text


def config_argument(exec_text: str) -> str | None:
    """The ``-config`` path an ExecStart names, shell quoting stripped.

    Quote-stripping is not hypothetical: ``auditing/checks/config.py`` records a
    live twin pair produced by a quoted path yielding ``configs/autopilot.toml'``
    — a distinct string from the same file unquoted, reported "unreadable".
    """
    m = _CONFIG_ARG.search(exec_text)
    if m is None:
        return None
    raw = m.group(1).rstrip("\\").strip().strip("\"'")
    return raw or None


def declared_basis(path: Path) -> tuple[str | None, str | None]:
    """``(basis, error)`` for a config file — parsed as TOML, not grepped.

    A grep for ``day_basis`` matches the key inside a comment, and every one of
    these files carries a comment block explaining the key. The parser is the
    only reader that agrees with the engine.
    """
    try:
        data = tomllib.loads(path.read_text())
    except OSError as exc:
        return None, f"unreadable: {type(exc).__name__}: {exc}"
    except tomllib.TOMLDecodeError as exc:
        return None, f"not valid TOML: {exc}"
    risk = data.get("risk")
    if not isinstance(risk, dict):
        return None, "no [risk] section"
    value = risk.get("day_basis")
    if value is None:
        return None, "[risk] present but day_basis absent"
    if not isinstance(value, str):
        return None, f"day_basis is {type(value).__name__}, not a string"
    return value, None


def expand_template(named: str, root: Path) -> list[str]:
    """Config paths a ``%i`` template can name, as repo-relative strings.

    ``sibyl-strat@.service`` names ``configs/paper_alpaca_%i.toml``. Each file the
    glob matches is a book an operator can start with one ``systemctl --user
    start sibyl-strat@<name>``, and it would start on UTC. Expanding is what
    makes this gate cover the class rather than the one unit that happened to be
    running when the defect was found.
    """
    pattern = _INSTANCE_SPECIFIER.sub("*", named)
    if _ANY_SPECIFIER.search(pattern):
        return []
    base = root / pattern
    try:
        matches = sorted(root.glob(str(Path(pattern))))
    except (OSError, ValueError):
        return []
    if not matches and base.exists():
        matches = [base]
    return [str(p.relative_to(root)) for p in matches if p.is_file()]


def _judge_config(
    unit: str, scope: str, named: str, rel: str, root: Path, *, via_template: bool
) -> Judgement:
    path = root / rel
    basis, err = declared_basis(path)
    if err is not None:
        return Judgement(
            unit=unit,
            scope=scope,
            config_named=named,
            config_read=str(path),
            status="undeclared",
            detail=err,
            via_template=via_template,
        )
    assert basis is not None
    if basis not in VALID_BASES:
        return Judgement(
            unit=unit,
            scope=scope,
            config_named=named,
            config_read=str(path),
            status="invalid",
            detail=(
                f"day_basis={basis!r} is not a name Civil.of_name resolves; the "
                f"book raises at startup. Expected one of {sorted(VALID_BASES)}"
            ),
            basis=basis,
            via_template=via_template,
        )
    return Judgement(
        unit=unit,
        scope=scope,
        config_named=named,
        config_read=str(path),
        status="ok",
        detail=f"declares day_basis = {basis!r}",
        basis=basis,
        via_template=via_template,
    )


def _judge_off_repo(unit: str, scope: str, named: str, today: dt.date) -> Judgement:
    entry = _OFF_REPO_UNITS.get(unit)
    if entry is None:
        return Judgement(
            unit=unit,
            scope=scope,
            config_named=named,
            config_read=None,
            status="off_repo_unrecorded",
            detail=(
                f"names {named}, which is outside the repo, and has no entry in "
                "_OFF_REPO_UNITS. Read the file on the host over read-only ssh, "
                "then record the path, the date and what you found — an "
                "unreadable config must not be a silent pass."
            ),
        )
    if entry.path != named:
        return Judgement(
            unit=unit,
            scope=scope,
            config_named=named,
            config_read=None,
            status="off_repo_moved",
            detail=(
                f"_OFF_REPO_UNITS records {entry.path!r} but ExecStart now names "
                f"{named!r}. The recorded host reading is about a different file; "
                "re-read the new one and update the entry (if it moved into the "
                "repo, delete the entry — this gate can judge it directly)."
            ),
        )
    try:
        expires = dt.date.fromisoformat(entry.expires)
    except ValueError:
        return Judgement(
            unit=unit,
            scope=scope,
            config_named=named,
            config_read=None,
            status="off_repo_bad_expiry",
            detail=f"expires={entry.expires!r} is not an ISO date",
        )
    if today > expires:
        return Judgement(
            unit=unit,
            scope=scope,
            config_named=named,
            config_read=None,
            status="off_repo_stale",
            detail=(
                f"host reading from {entry.read_on_host_utc} expired {entry.expires}. "
                f"Re-read {named} on the host and refresh the entry."
            ),
        )
    return Judgement(
        unit=unit,
        scope=scope,
        config_named=named,
        config_read=None,
        status="off_repo_recorded",
        detail=(
            f"NOT checkable from the repo. Read on host {entry.read_on_host_utc}, "
            f"expires {entry.expires}: {entry.finding}"
        ),
    )


def build_report(root: Path = ROOT, today: dt.date | None = None) -> Report:
    today = today or dt.datetime.now(dt.UTC).date()
    report = Report()
    for unit_path in tracked_unit_files(root):
        try:
            text = unit_path.read_text()
        except OSError:
            continue
        exec_text = exec_start_text(text)
        if not exec_text or not runs_ocaml_engine(exec_text):
            continue
        named = config_argument(exec_text)
        if named is None:
            # A DX unit with no -config runs a non-book subcommand (`serve`,
            # `festina-write`). No book, no basis, nothing to assert.
            continue
        scope = "user" if unit_path.parent.name == "systemd-user" else "system"
        unit = unit_path.name

        if named.startswith("/"):
            report.off_repo.append(_judge_off_repo(unit, scope, named, today))
            continue

        if _ANY_SPECIFIER.search(named):
            expanded = expand_template(named, root)
            if not expanded:
                report.judgements.append(
                    Judgement(
                        unit=unit,
                        scope=scope,
                        config_named=named,
                        config_read=None,
                        status="unresolved_specifier",
                        detail=(
                            "ExecStart carries a systemd specifier this check "
                            "cannot expand to real files, so no config was read."
                        ),
                    )
                )
                continue
            for rel in expanded:
                report.judgements.append(
                    _judge_config(unit, scope, named, rel, root, via_template=True)
                )
            continue

        if not (root / named).is_file():
            report.judgements.append(
                Judgement(
                    unit=unit,
                    scope=scope,
                    config_named=named,
                    config_read=str(root / named),
                    status="missing",
                    detail="ExecStart names a config that does not exist in the repo",
                )
            )
            continue

        report.judgements.append(_judge_config(unit, scope, named, named, root, via_template=False))
    return report


def render(report: Report, *, quiet: bool) -> str:
    lines: list[str] = []
    ok = [j for j in report.judgements if j.ok]
    bad = report.violations
    recorded = [j for j in report.off_repo if j.ok]

    if not quiet:
        lines.append("OCaml DX books — risk.day_basis, resolved through each unit's ExecStart")
        lines.append("")
        for j in sorted(ok, key=lambda j: (j.config_read or "", j.unit)):
            tag = " (via template)" if j.via_template else ""
            lines.append(f"  OK    {j.config_read}{tag}")
            lines.append(f"        named by {j.unit} [{j.scope}] — {j.detail}")
        if recorded:
            lines.append("")
            lines.append("  NOT CHECKABLE FROM THE REPO — read on the host, re-read on expiry:")
            for j in recorded:
                lines.append(f"    {j.unit} [{j.scope}] -> {j.config_named}")
                lines.append(f"        {j.detail}")
        lines.append("")

    if bad:
        lines.append(f"FAIL: {len(bad)} DX book config(s) without a usable risk.day_basis")
        lines.append("")
        for j in sorted(bad, key=lambda j: (j.unit, j.config_read or "")):
            where = j.config_read or j.config_named
            lines.append(f"  {j.status.upper()}  {where}")
            lines.append(f"        named by {j.unit} [{j.scope}] (ExecStart: {j.config_named})")
            lines.append(f"        {j.detail}")
        lines.append("")
        lines.append(
            "A book with no declared basis starts on INTERNAL_UTC, which rolls the "
            "daily-loss budget at 20:00 America/New_York — mid-session for any US venue."
        )
        lines.append(
            'Add `day_basis = "<NAME>"` under [risk], choosing from the calendar the '
            "book actually takes risk on: " + ", ".join(sorted(VALID_BASES)) + "."
        )
    else:
        lines.append(
            f"OK: {len(ok)} DX book config(s) declare risk.day_basis; "
            f"{len(recorded)} off-repo config(s) recorded from the host."
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--json", action="store_true", help="emit the full report as JSON")
    parser.add_argument("--quiet", action="store_true", help="print violations only")
    args = parser.parse_args(argv)

    report = build_report(args.root)
    if args.json:
        print(
            json.dumps(
                {
                    "judgements": [j.as_row() for j in report.judgements],
                    "off_repo": [j.as_row() for j in report.off_repo],
                    "violations": len(report.violations),
                },
                indent=2,
            )
        )
    else:
        print(render(report, quiet=args.quiet))
    return 1 if report.violations else 0


if __name__ == "__main__":
    sys.exit(main())
