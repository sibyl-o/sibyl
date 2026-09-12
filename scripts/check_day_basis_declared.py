#!/usr/bin/env python3
"""Every OCaml DX book must declare the RIGHT ``risk.day_basis`` — in the config its unit names.

ADR-029 companion gate. The failure this exists to stop is a CONFIG TWIN, not a
code defect: PR #2163 added ``day_basis`` to four DX configs, and
``sibyl-dx-paper`` went on running on UTC for a day afterwards because its
``ExecStart`` names ``configs/paper_alpaca_delta_hedge.toml`` — a fifth file
nobody looked at. Measured on gmk 2026-09-11 11:03:37 EDT, that book's own log::

    kill_switch: this book declares no risk.day_basis, so its daily-loss budget
    runs on UTC -- which rolls at 20:00 America/New_York, mid-session for any US
    venue.

Presence is not the property that matters. ``INTERNAL_UTC`` is a name
``Civil.of_name`` resolves, and it is the SAME calendar an empty declaration
falls back to — so a gate that only asked "is some valid name present" would
pass a US-equity book that had written down the exact hazard. Every judged config
therefore has an expected basis recorded in :data:`EXPECTED_BASIS`, chosen from
what that book trades, and the gate compares against it. A DX config with no
entry is a violation: a new book must have its calendar chosen by a person, not
defaulted by a matcher.

Why this resolves ``ExecStart`` instead of globbing ``configs/``:

* ``configs/`` holds twins. ``configs/paper_alpaca_delta_hedge.toml`` and
  ``ocaml/configs/paper_alpaca_delta_hedge.toml`` are two files with one name,
  and only ``ExecStart`` says which one a book loads. A glob-and-assert check
  passes on the file it happened to read, which is worse than no check — it
  reports a book as guarded while the book runs on UTC. So every config-level
  judgement prints the path it read; the ones that read nothing say so with a
  status rather than a path.

What this reads, exactly: git-tracked ``deploy/systemd*/**/*.service`` — the
unit FILES a merge changes, which is the right oracle for a PRE-MERGE gate. It
does NOT read the live host, so a drop-in, a hand-edited unit, or a unit that
was never redeployed can still run undeclared with this green. That drift is a
host-side question; see "Not covered".

Why only the OCaml books, and not every ``configs/paper_*.toml``:

  Python books reach their basis through ``cli/factory.py`` -> ``RiskManager``
  -> ``KillSwitch`` carrying the book's ``domain``, and an undeclared
  ``day_basis`` then resolves through ``_DOMAIN_BASIS`` in
  ``src/sibyl/risk/kill_switch.py`` — where an unknown domain RAISES. For those
  books, omitting the key is correct, and demanding it of the ~40 configs with a
  ``[risk]`` section would be noise that teaches readers to skip this gate.

  That is a claim about Python books launched WITH a domain, and it is the only
  claim made here. ``KillSwitch.__init__`` also has ``elif domain is None:
  self._basis = Basis.INTERNAL_UTC`` behind a ``logger.warning`` — so a Python
  unit whose ExecStart omits ``--domain`` fails open exactly the way the OCaml
  engine does. That hole is real and is NOT covered by this gate (see "Not
  covered"). The OCaml half is gated first because it has no domain to fall back
  on at all: ``Civil.of_declared ""`` seats the book on ``INTERNAL_UTC`` and only
  warns, and a book on the wrong daily-loss day looks completely healthy.

Not covered, deliberately — named rather than left to be discovered:

1. **Live-host drift.** This reads repo unit files. The host-side counterpart
   (diffing live ``systemctl show -p ExecStart`` against these) is a separate
   change: ``StateProbe`` (PR #2171) collects units already but does not collect
   ``ExecStart``.
2. **Python units with no ``--domain``.** See above.
3. **Off-repo configs.** A config outside the repo cannot be read here. Those
   units live in :data:`_OFF_REPO_UNITS` with the path they must still name, when
   a human last read the file on the host, and what was found. The entry is a
   PREDICATE: it fails if the unit stops naming that exact path, or once the
   host reading passes its expiry. An off-repo unit with no entry fails outright.
   What the entry does NOT do is re-verify its own finding — if that file gains
   content tomorrow, only the expiry will catch it.

Usage::

    python scripts/check_day_basis_declared.py          # exit 1 on any violation
    python scripts/check_day_basis_declared.py --json   # machine-readable
    python scripts/check_day_basis_declared.py --quiet  # suppress the per-config OK list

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

from sibyl.civil import Basis
from sibyl.civil import today as civil_today

ROOT = Path(__file__).resolve().parents[1]

#: The basis names ``Sibyl_risk.Civil.of_name`` resolves (ocaml/lib/risk/civil.ml).
#: Membership is necessary but NOT sufficient — see :data:`EXPECTED_BASIS`.
VALID_BASES: frozenset[str] = frozenset(
    {"KALSHI_ET", "NYSE_SESSION", "CME_TRADE_DATE", "VENUE_UTC", "INTERNAL_UTC"}
)

#: The calendar each DX book's config must declare, by repo-relative path.
#:
#: Explicit rather than derived from the filename or the exchange field, because
#: deriving the calendar is the move that produced the defect. Each entry is a
#: decision about what that book trades:
#:
#: * ``configs/paper_alpaca_*.toml`` — US equity options on Alpaca. The book's
#:   risk day is an NYSE session. Agrees with ``_DOMAIN_BASIS["equities"]``
#:   in ``src/sibyl/risk/kill_switch.py``, reached independently by the Python
#:   twin for the same underlyings.
#: * ``configs/paper_ibkr_dx.toml`` — CME futures; the trade date opens 17:00 CT
#:   on the PREVIOUS calendar day.
#: * ``configs/paper_kalshi_dx.toml`` — Kalshi settles on the US Eastern civil day.
#: * ``ocaml/configs/paper_*.toml`` — Deribit BTC perps/options; a crypto venue
#:   that publishes on UTC, declared as a choice rather than inherited.
#:
#: A DX config absent from this table is a violation, not a pass. That is the
#: point: a new book cannot arrive with its calendar picked by a default.
EXPECTED_BASIS: dict[str, str] = {
    "configs/paper_alpaca_butterfly.toml": "NYSE_SESSION",
    "configs/paper_alpaca_calendar_spread.toml": "NYSE_SESSION",
    "configs/paper_alpaca_collar.toml": "NYSE_SESSION",
    "configs/paper_alpaca_covered_call.toml": "NYSE_SESSION",
    "configs/paper_alpaca_delta_hedge.toml": "NYSE_SESSION",
    "configs/paper_alpaca_dispersion.toml": "NYSE_SESSION",
    "configs/paper_alpaca_dx_full.toml": "NYSE_SESSION",
    "configs/paper_alpaca_earnings_straddle.toml": "NYSE_SESSION",
    "configs/paper_alpaca_gamma_scalp.toml": "NYSE_SESSION",
    "configs/paper_alpaca_iron_condor.toml": "NYSE_SESSION",
    "configs/paper_alpaca_protective_put.toml": "NYSE_SESSION",
    "configs/paper_alpaca_vol_arb.toml": "NYSE_SESSION",
    "configs/paper_alpaca_vrp_harvest.toml": "NYSE_SESSION",
    "configs/paper_ibkr_dx.toml": "CME_TRADE_DATE",
    "configs/paper_kalshi_dx.toml": "KALSHI_ET",
    "ocaml/configs/paper_delta_hedge.toml": "VENUE_UTC",
    "ocaml/configs/paper_market_maker.toml": "VENUE_UTC",
    "ocaml/configs/paper_vol_arb.toml": "VENUE_UTC",
}

#: The DX engine's executable, matched as the executable TOKEN rather than as a
#: substring of the whole command: ``/bin/echo main.exe -config x.toml`` runs
#: echo, not a book.
_OCAML_ENGINE = "main.exe"

#: systemd's ExecStart prefix characters, stripped before reading argv[0].
_EXEC_PREFIXES = "-@+!:"

#: The repo checkout a deployed unit runs from. A unit that names a RELATIVE
#: config resolves it against its own ``WorkingDirectory``, so this gate may only
#: resolve such a path against the repo when the unit's cwd IS the repo. Two DX
#: units already run with a different cwd (``/home/sibyl/sibyl/ocaml``), so this
#: is a live distinction, not a hypothetical one.
_DEPLOY_ROOT = "/home/sibyl/sibyl"

#: ``-config <path>`` / ``-config=<path>``, anchored to an argument boundary so
#: that neither ``--config`` (the PYTHON cli's flag, a different engine whose
#: books are correct to omit the key) nor a longer option ending in ``-config``
#: can satisfy it. Tab counts as a separator; systemd allows it.
_CONFIG_ARG = re.compile(r"(?:^|\s)-config(?:=|\s+)(\S+)")

_EXEC_LINE = re.compile(r"^\s*ExecStart\s*=")
_WORKING_DIR = re.compile(r"^\s*WorkingDirectory\s*=\s*(\S+)\s*$")

#: ``%i``/``%I`` is the instance name, which for a template unit is exactly the
#: varying part of the config filename. ``%%`` is systemd's escape for a literal
#: percent and is neutralised first so ``%%i`` is not read as an instance.
_ESCAPED_PERCENT = "\x00"
_INSTANCE_SPECIFIER = re.compile(r"%[iI]")
#: Any OTHER specifier leaves a path this cannot resolve to real bytes.
_ANY_SPECIFIER = re.compile(r"%[a-zA-Z]")


class DiscoveryError(RuntimeError):
    """Unit discovery itself failed, so no judgement can be trusted.

    Separate from "no violations found" on purpose. The first version returned an
    empty list here, and a tree where ``git ls-files`` failed printed
    ``OK: 0 DX book config(s) declare risk.day_basis`` and exited 0 — a gate whose
    own reason to exist is that a pass you cannot trust is worse than no gate.
    """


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

    What this cannot do is re-verify its own ``finding``. If the file is created
    tomorrow with no ``day_basis``, nothing here notices until ``expires``. That
    is why the expiry is months rather than years, and why the host-side probe is
    listed as the missing layer in the module docstring.
    """

    path: str
    read_on_host_utc: str
    finding: str
    expires: str


#: Keyed by unit filename. Every entry was read over read-only ssh, and the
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
        expires="2026-12-31",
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

    Raises :class:`DiscoveryError` rather than returning ``[]`` when git cannot
    answer — see that class.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "deploy"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DiscoveryError(f"`git ls-files deploy` could not run under {root}: {exc}") from exc
    if proc.returncode != 0:
        raise DiscoveryError(
            f"`git ls-files deploy` exited {proc.returncode} under {root}: "
            f"{proc.stderr.strip()[:200]}"
        )
    paths: list[Path] = []
    for line in proc.stdout.splitlines():
        rel = Path(line.strip())
        if rel.suffix != ".service" or len(rel.parts) < 2:
            continue
        if not rel.parts[1].startswith("systemd"):
            continue
        paths.append(root / rel)
    return sorted(paths)


def exec_start_lines(unit_text: str) -> list[str]:
    """Each ``ExecStart=`` value as its own command, with systemd's reset honored.

    One entry per line rather than one joined blob, because systemd treats them
    as separate commands: a ``Type=oneshot`` unit runs all of them, and an EMPTY
    ``ExecStart=`` clears everything assigned before it. Joining them let a
    single ``-config`` search span two commands, so a unit whose first command
    was declared and second was not went green.

    ``ExecStartPre``/``ExecStartPost`` are excluded: ``sibyl-dx-kernel.service``
    has ``ExecStartPre=/usr/bin/test -x .../main.exe``, which names the engine
    without running a book.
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
            value = buf.strip()
            if not value:
                out.clear()  # systemd: an empty assignment resets the list
            else:
                out.append(value)
        i += 1
    return out


def working_directory(unit_text: str) -> str | None:
    """The unit's ``WorkingDirectory=``, or ``None`` when it sets none."""
    found: str | None = None
    for line in unit_text.splitlines():
        m = _WORKING_DIR.match(line)
        if m:
            found = m.group(1).strip().strip("\"'")
    return found


def runs_ocaml_engine(exec_text: str) -> bool:
    """True when this command's EXECUTABLE is the DX engine.

    argv[0] after systemd's prefix characters, compared by basename — not a
    substring of the whole command. ``/bin/echo main.exe -config x.toml`` runs
    echo; treating it as a book would judge a config no engine ever reads.
    """
    tokens = exec_text.split()
    if not tokens:
        return False
    argv0 = tokens[0].lstrip(_EXEC_PREFIXES).strip("\"'")
    return bool(argv0) and Path(argv0).name == _OCAML_ENGINE


def mentions_engine(exec_text: str) -> bool:
    """True when the engine appears as a token that is NOT argv[0].

    A wrapper — ``/usr/bin/env``, ``nice``, ``sh -c`` — runs the book while
    argv[0] is the wrapper. Round 1 fixed a false positive (``/bin/echo
    main.exe``) by matching argv[0]; round 2 (Grok, DeepSeek, GLM, Kimi, all
    independently) showed that trade made the whole wrapper class vanish with NO
    judgement at all — the same silent pass in a new costume, and a direct
    contradiction of this module's promise that what it cannot read gets a
    status. Such a command is now a violation rather than a skip.
    """
    tokens = exec_text.split()
    return any(Path(t.strip("\"'")).name == _OCAML_ENGINE for t in tokens[1:])


def config_argument(exec_text: str) -> str | None:
    """The ``-config`` path a single ExecStart command names, quoting stripped.

    The LAST match within the command, because OCaml's ``Arg.parse`` applies
    arguments in order and a repeated flag is last-wins; taking the first would
    judge a file the engine overrides.

    Quote-stripping is not hypothetical: ``auditing/checks/config.py`` records a
    live twin pair produced by a quoted path yielding ``configs/autopilot.toml'``
    — a distinct string from the same file unquoted, reported "unreadable".
    """
    matches = _CONFIG_ARG.findall(exec_text)
    if not matches:
        return None
    raw = matches[-1].rstrip("\\").strip().strip("\"'")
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


def render_specifiers(named: str) -> tuple[str, str] | None:
    """``(kind, path)`` for a ``-config`` argument, or ``None`` if unresolvable.

    ``kind`` is ``"glob"`` when the argument carries an instance specifier and
    ``"literal"`` otherwise. ``None`` means a specifier this cannot expand to
    real bytes (``%h``, ``%t``, …), which the caller reports rather than skips.

    ``%%`` is systemd's escape for ONE literal percent, so it is neutralised
    before the ``%i`` substitution and restored as a single ``%`` — not as
    ``%%``. Round 2 (GLM, DeepSeek): restoring two characters made the gate look
    for a file named ``p_%%i.toml`` while systemd hands the engine
    ``p_%i.toml``. Usually that merely reports unresolvable, but with a
    ``%%``-named twin on disk it reads the wrong file — this gate's own defect
    class, rebuilt inside the gate.
    """
    neutral = named.replace("%%", _ESCAPED_PERCENT)
    is_template = bool(_INSTANCE_SPECIFIER.search(neutral))
    pattern = _INSTANCE_SPECIFIER.sub("*", neutral)
    if _ANY_SPECIFIER.search(pattern):
        return None
    return ("glob" if is_template else "literal", pattern.replace(_ESCAPED_PERCENT, "%"))


def expand_template(pattern: str, root: Path) -> list[str]:
    """Repo-relative config paths a rendered ``%i`` glob matches.

    ``sibyl-strat@.service`` names ``configs/paper_alpaca_%i.toml``. Each file the
    glob matches is a book an operator can start with one ``systemctl --user
    start sibyl-strat@<name>``, and it would start on UTC. Expanding is what
    makes this gate cover the class rather than the one unit that happened to be
    running when the defect was found.

    Takes an already-rendered pattern from :func:`render_specifiers`, so the
    ``%%`` rule lives in exactly one place.
    """
    try:
        matches = sorted(root.glob(pattern))
    except (OSError, ValueError):
        return []
    return [str(p.relative_to(root)) for p in matches if p.is_file()]


def _judge_config(
    unit: str, scope: str, named: str, rel: str, root: Path, *, via_template: bool
) -> Judgement:
    def verdict(status: str, detail: str, basis: str | None = None) -> Judgement:
        return Judgement(
            unit=unit,
            scope=scope,
            config_named=named,
            config_read=str(root / rel),
            status=status,
            detail=detail,
            basis=basis,
            via_template=via_template,
        )

    basis, err = declared_basis(root / rel)
    if err is not None:
        return verdict("undeclared", err)
    assert basis is not None
    if basis not in VALID_BASES:
        return verdict(
            "invalid",
            f"day_basis={basis!r} is not a name Civil.of_name resolves; the book "
            f"raises at startup. Expected one of {sorted(VALID_BASES)}",
            basis,
        )
    expected = EXPECTED_BASIS.get(rel)
    if expected is None:
        return verdict(
            "unexpected_book",
            f"declares {basis!r}, but this config has no entry in EXPECTED_BASIS. "
            "Decide the calendar this book takes risk on and record it there — a "
            "DX book must not inherit a calendar from whatever it happened to say.",
            basis,
        )
    if basis != expected:
        return verdict(
            "wrong_basis",
            f"declares {basis!r} but EXPECTED_BASIS records {expected!r} for this "
            "book. A valid name is not the right name: INTERNAL_UTC and VENUE_UTC "
            "are the very calendar that rolls at 20:00 America/New_York.",
            basis,
        )
    return verdict("ok", f"declares day_basis = {basis!r}", basis)


def _judge_off_repo(unit: str, scope: str, named: str, today: dt.date) -> Judgement:
    def verdict(status: str, detail: str) -> Judgement:
        return Judgement(
            unit=unit,
            scope=scope,
            config_named=named,
            config_read=None,
            status=status,
            detail=detail,
        )

    entry = _OFF_REPO_UNITS.get(unit)
    if entry is None:
        return verdict(
            "off_repo_unrecorded",
            f"names {named}, which is outside the repo, and has no entry in "
            "_OFF_REPO_UNITS. Read the file on the host over read-only ssh, then "
            "record the path, the date and what you found — an unreadable config "
            "must not be a silent pass.",
        )
    if entry.path != named:
        return verdict(
            "off_repo_moved",
            f"_OFF_REPO_UNITS records {entry.path!r} but ExecStart now names "
            f"{named!r}. The recorded host reading is about a different file; "
            "re-read the new one and update the entry (if it moved into the repo, "
            "delete the entry — this gate can judge it directly).",
        )
    try:
        expires = dt.date.fromisoformat(entry.expires)
    except ValueError:
        return verdict("off_repo_bad_expiry", f"expires={entry.expires!r} is not an ISO date")
    if today > expires:
        return verdict(
            "off_repo_stale",
            f"host reading from {entry.read_on_host_utc} expired {entry.expires}. "
            f"Re-read {named} on the host and refresh the entry.",
        )
    return verdict(
        "off_repo_recorded",
        f"NOT checkable from the repo. Read on host {entry.read_on_host_utc}, "
        f"expires {entry.expires}: {entry.finding}",
    )


def build_report(root: Path = ROOT, today: dt.date | None = None) -> Report:
    """Judge every DX book a tracked unit file names.

    Raises :class:`DiscoveryError` when unit discovery fails or finds no unit
    files at all — a report over zero units must never render as a pass.
    """
    # ADR-029: name the calendar rather than coercing an instant to a day. This
    # one is INTERNAL_UTC on purpose — it dates a bookkeeping window (has a
    # recorded host reading expired?), not a session any book takes risk on, and
    # `civil.py` documents INTERNAL_UTC as exactly that: "an internal accounting
    # window, declared as a choice". Caught by `check_civil_day_basis.py` on this
    # very PR, which is the gate working.
    today = today or civil_today(Basis.INTERNAL_UTC)
    unit_paths = tracked_unit_files(root)
    if not unit_paths:
        raise DiscoveryError(
            f"no tracked deploy/systemd*/**/*.service files under {root} — this gate "
            "judged nothing, which is not the same as finding nothing wrong."
        )

    report = Report()
    for unit_path in unit_paths:
        try:
            text = unit_path.read_text()
        except OSError as exc:
            raise DiscoveryError(f"unit file {unit_path} could not be read: {exc}") from exc

        scope = "user" if unit_path.parent.name == "systemd-user" else "system"
        unit = unit_path.name
        cwd = working_directory(text)

        for command in exec_start_lines(text):

            def flag(status: str, detail: str, named: str = "") -> None:
                report.judgements.append(
                    Judgement(
                        unit=unit,
                        scope=scope,
                        config_named=named,
                        config_read=None,
                        status=status,
                        detail=detail,
                    )
                )

            if not runs_ocaml_engine(command):
                if mentions_engine(command):
                    # A wrapper runs the book while argv[0] is the wrapper. Not a
                    # skip: an engine this cannot attribute to a config is the
                    # silent pass this gate exists to refuse.
                    flag(
                        "indirect_invocation",
                        f"argv[0] is {command.split()[0]!r}, not the DX engine, but the "
                        "command runs the engine through it. This gate cannot tell which "
                        "config that book loads. Invoke the engine directly, or teach this "
                        "check the wrapper.",
                        config_argument(command) or "",
                    )
                continue
            named = config_argument(command)
            if named is None:
                # A DX command with no -config runs a non-book subcommand
                # (`serve`, `festina-write`). No book, no basis to assert.
                continue

            rendered = render_specifiers(named)
            if rendered is None:
                flag(
                    "unresolved_specifier",
                    "ExecStart carries a systemd specifier this check cannot expand to "
                    "real files, so no config was read.",
                    named,
                )
                continue
            kind, resolved = rendered

            # An absolute path INSIDE the deploy checkout is a repo file with a
            # long name, and must be judged like one. Round 2 (GLM): routing it
            # to the off-repo branch let a contributor follow that branch's own
            # remediation and convert a fully checkable config into an
            # expiry-gated pass, bypassing EXPECTED_BASIS entirely.
            if resolved.startswith(_DEPLOY_ROOT + "/"):
                resolved = resolved[len(_DEPLOY_ROOT) + 1 :]
            elif resolved.startswith("/"):
                report.off_repo.append(_judge_off_repo(unit, scope, resolved, today))
                continue
            # A relative path is resolved by the engine against the unit's own
            # working directory. Reading it against the repo is only the same
            # file when that cwd IS the repo checkout.
            elif cwd != _DEPLOY_ROOT:
                flag(
                    "cwd_not_repo_root",
                    f"names a RELATIVE config but the unit's WorkingDirectory is {cwd!r}, "
                    f"not {_DEPLOY_ROOT!r}. The engine would resolve it against that "
                    "directory, so no file here is known to be the one it reads.",
                    named,
                )
                continue

            if kind == "glob":
                expanded = expand_template(resolved, root)
                if not expanded:
                    flag(
                        "template_matched_nothing",
                        f"the instance template renders to {resolved!r}, which matches no "
                        "file in the repo, so no config was read.",
                        named,
                    )
                    continue
                for rel in expanded:
                    report.judgements.append(
                        _judge_config(unit, scope, named, rel, root, via_template=True)
                    )
                continue

            if not (root / resolved).is_file():
                report.judgements.append(
                    Judgement(
                        unit=unit,
                        scope=scope,
                        config_named=named,
                        config_read=str(root / resolved),
                        status="missing",
                        detail="ExecStart names a config that does not exist in the repo",
                    )
                )
                continue

            report.judgements.append(
                _judge_config(unit, scope, named, resolved, root, via_template=False)
            )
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
            where = j.config_read or f"(no file read) {j.config_named}"
            lines.append(f"  {j.status.upper()}  {where}")
            lines.append(f"        named by {j.unit} [{j.scope}] (ExecStart: {j.config_named})")
            lines.append(f"        {j.detail}")
        lines.append("")
        lines.append(
            "A book with no declared basis starts on INTERNAL_UTC, which rolls the "
            "daily-loss budget at 20:00 America/New_York — mid-session for any US venue."
        )
        lines.append(
            "Declare the calendar the book actually takes risk on, and record the same "
            "name in EXPECTED_BASIS. Valid names: " + ", ".join(sorted(VALID_BASES)) + "."
        )
    else:
        lines.append(
            f"OK: {len(ok)} DX book config(s) declare the basis EXPECTED_BASIS records; "
            f"{len(recorded)} off-repo config(s) recorded from the host."
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--json", action="store_true", help="emit the full report as JSON")
    parser.add_argument("--quiet", action="store_true", help="suppress the per-config OK list")
    args = parser.parse_args(argv)

    try:
        report = build_report(args.root)
    except DiscoveryError as exc:
        # Exit 2, distinct from 1: "I could not look" is not "I looked and it
        # was fine", and it is not an ordinary violation either.
        print(f"DISCOVERY FAILED: {exc}", file=sys.stderr)
        print(
            "This gate judged nothing. Treat it as RED — it cannot tell you a book is guarded.",
            file=sys.stderr,
        )
        return 2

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
