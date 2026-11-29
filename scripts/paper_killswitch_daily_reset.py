"""Reset latched paper-trader kill switches when each book's OWN civil day rolls.

Runs HOURLY via sibyl-paper-killswitch-reset.timer, and skips every book whose
day has not rolled yet. The schedule is coarse on purpose: the books no longer
share a day — Kalshi books and the leagues roll at ET midnight, the futures book
at 17:00 CT, crypto at UTC midnight — and no single OnCalendar expresses all
three without drifting from the table in ``risk/kill_switch.py``. The skip
carries the semantics; the timer only decides how often it is asked.

It used to run once at 00:05 UTC. That fires at 20:06 EDT, verified on the host.
This script CLEARS a halt, so its clock and the kill switch's clock are one
control: a book halted at 19:00 ET for exhausting its daily budget was being
resumed into the same evening slate, with a fresh budget, by the job meant to
recover it the next day.

KillSwitch.reset() exists but has no automated caller — by design (see
kill_switch.py:H6) the switch latches indefinitely after a trip and
requires manual operator reset. This is correct for live trading but
wrong for paper-mode flywheel feeders: a tripped switch starves the
online-learning loop. This script makes paper-mode traders auto-recover
once their own day rolls, so settlement events keep flowing.

A BOOK IS A UNIT (#2374). Each book is the systemd user unit that runs it, and
everything else is read from what that unit RUNS: ``systemctl --user show``'s
ExecStart gives ``--config`` and ``--domain``, the config gives
``[trader] checkpoint_path`` (exactly as ``sibyl run --config`` loads it), and the
unit's WorkingDirectory anchors a relative path. Never a name rule: two books run
``--domain weather`` and two run ``--domain futures``, and the old rule
``data/paper_{domain}_state.json`` / ``sibyl-paper-{domain}.service`` found NEITHER
weather checkpoint (``data/paper_state_weather_v2.json``,
``data/paper_weather_ensemble_state.json``) and would have stopped the wrong unit
for the ensemble. The ensemble tripped on 2026-10-04 and nothing could clear it.

THE GATES (#2374 round 1). This runs hourly, unattended, against a risk control, so
it acts only when every one of these holds, and says which one did not:
  - the unit runs PAPER mode, read from its ExecStart by ``sibyl run``'s own parser,
    strictly (round 2): the last of ``--paper``/``--no-paper`` wins, a repeated
    ``--config`` is the last one, and a line ``sibyl run`` itself would refuse (an
    unknown option, a value on a flag) is a named error, before any stop or write;
  - the trip is a daily PAPER limit: ``drawdown`` or ``daily_loss``
    (ELIGIBLE_REASONS). A manual trip, a ledger-divergence trip, a supervisor pause,
    an unknown or empty reason is preserved for an operator, and its reason printed;
  - the book's own civil day has rolled past the trip;
  - the unit is ACTIVE. An inactive or failed unit was stopped by someone, and that
    someone decides: not reset. A unit mid-transition is skipped, and the next run
    retries;
  - the stop COMPLETED: ``systemctl stop`` returned 0 and the unit reads inactive or
    failed. Otherwise nothing is written, because a trader still running overwrites
    the reset with its next checkpoint;
  - at most ONE reset ATTEMPT per run (MAX_RESETS_PER_RUN, round 2): the slot is
    taken inside the operational path, immediately before the record and the stop, so
    no path can stop a unit without it (round 3), and whatever happens next it stays
    spent. A start this run issues to recover a book it left down spends it too. A book
    whose first decision is negative is reported, never handed to the operational
    path, so a checkpoint that flips between two reads cannot be stopped without one.
    The job is a oneshot with TimeoutStartSec=180; on
    gmk a trader stops within 90 s (mlb, a notify unit, within 30 s and starts within
    90 s), so one stop + start, at most ~120 s, fits with margin; two might not
    (30 + 90 + 90 = 210 s). A second eligible book waits for the next hour.
  - never a book left down silently (round 2): before its stop the unit is recorded
    in INFLIGHT_PATH, and the record is cleared only once a start leaves it active.
    At the top of EVERY run, a leftover record means this job stopped that unit and
    never saw it back up: the run starts it, says so, and exits 1 until it is active.
    "Whoever stopped it decides" is for units WITHOUT a record. The record is fsynced,
    with its directory, so a host crash cannot lose a stop it describes (round 3).
  - ONE run at a time (round 3): an exclusive flock on a lock file beside the record is
    held from recovery to exit, by the timer's runs and manual runs alike (--dry-run
    too, so its report is coherent). A run that cannot take it says so, touches
    nothing, and exits 0. The coordinated deploy runs this by hand right after the
    timer's :05 run, which is exactly the overlap this prevents.

Per book that passes them:
  1. stop the unit, and check the stop completed (above);
  2. re-read the checkpoint (the trader writes a final one on stop) and decide again;
  3. rebase the kill switch with the paper-mode rebase
     (``KillSwitch.rebase_for_paper_reset``) at the book's equity, and reset the
     DrawdownMonitor at the same equity;
  4. write back ONLY the ``kill_switch`` and ``drawdown`` sections, atomically
     (a temp file, then ``os.replace``);
  5. start the unit, and check it is active. A failed start is a named failure,
     never reported as started.

The equity is the tracker's (``PnLTracker.total_equity_cents``), never the switch's
own ``current_equity_cents``: that is the value at the trip, and goes stale while
the book is halted (the ensemble: 83753 at the trip, 88589 since). The rebase sets
the peak, current and day-start equity to it, so the drawdown budget restarts from
what the book actually holds. A plain ``reset()`` would keep the old peak (101728)
and leave ~2% of headroom under a 15% threshold.

Cash is untouched, so no ``_BANKROLL_`` row is needed. Only the two kill-switch
sections are rewritten, and every other key, including cash, initial equity,
realized P&L, positions, P&L history and the applied adjustment keys, keeps its
bytes. Round-tripping through ``PnLTracker.save_checkpoint`` would append a P&L
history snapshot and rebuild every field. R3's cash identity (``check_r3``) reads
initial equity, cash and realized P&L, and none of them moves. The output prints the
cash before and after, as computed from what is (or would be) written.

``--dry-run`` writes nothing and stops nothing. It prints, per book, what a real run
would change (trigger reason, triggered, peak, current and day-start equity, the day
key, the drawdown peak, cash, the unit's stop/start), and an explicit line for every
book it would leave alone and why. The hourly timer's own run is NOT a dry run.

Leaves a book alone, with a line saying why, when:
    - its config declares no ``checkpoint_path`` (the book persists no kill switch;
      a restart clears its in-memory latch)
    - the checkpoint has no kill_switch section (old-style state files)
    - it is not triggered
    - its trip reason is not a daily paper limit
    - it is still on this book's current day
    - the stored day key carries a different basis, or no basis at all (a
      pre-migration checkpoint). It resolves itself on the next roll, once the
      book has written a tagged key.
    - the unit is not active, or is mid-transition
    - another book was reset earlier in this run

A book it cannot LOCATE, or one that is not in paper mode, is a loud error naming the
book, never a silent skip: a unit that is not loaded, an ExecStart that is not a paper
``sibyl run`` with ``--config`` and ``--domain``, a config that does not load, a domain
with no day basis, or a declared checkpoint that is missing or unreadable. So is a stop
that does not complete, a failed write, and a failed start. Every other book is still
visited, and the run exits 1.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Ensure the project src/ is importable when run from systemd as a script.
# Every `sibyl` import MUST come after this: under systemd the script runs from a
# working directory with no `sibyl` on the path, so an import placed above the
# insert fails at startup — and the failure is a dead recovery job, which shows up
# as books that never un-halt.
_THIS = Path(__file__).resolve()
_REPO = _THIS.parent.parent  # /home/sibyl/sibyl/
sys.path.insert(0, str(_REPO / "src"))

from sibyl.civil import Basis, civil_day  # noqa: E402
from sibyl.monitoring.pnl_tracker import PnLTracker  # noqa: E402
from sibyl.risk.drawdown_monitor import DrawdownMonitor  # noqa: E402
from sibyl.risk.kill_switch import _DOMAIN_BASIS, KillSwitch  # noqa: E402
from sibyl.risk.risk_manager import _resolve_day_basis  # noqa: E402

logging.basicConfig(
    format="paper_killswitch_reset: %(message)s",
    level=logging.INFO,
    stream=sys.stderr,
)
logger = logging.getLogger(__name__)

# The paper books this job recovers, by the systemd USER unit that runs each one.
# Every domain in `_DOMAIN_BASIS` must be run by at least one of them, or a book on
# that calendar is never visited: a halt that never clears, with no log line (pinned
# against the repo's own unit files by test_every_basis_domain_has_a_book).
# "futures" was once missing from the old domain list, so a futures latch sat
# triggered for days. The weather ensemble and the futures commodity book were never
# visited at all until #2374.
BOOK_UNITS = (
    "sibyl-paper-crypto.service",
    "sibyl-paper-economics.service",
    "sibyl-paper-nfl.service",
    "sibyl-paper-weather.service",
    "sibyl-paper-weather-ensemble.service",
    "sibyl-paper-equities.service",
    "sibyl-paper-futures.service",
    "sibyl-paper-futures-commodity.service",
)

#: Books RETIRED from this job, by domain, with the reason. A retired book's unit is
#: stopped and disabled, so the job would skip it as inactive every hour anyway; the
#: entry makes the retirement a declaration, and keeps its calendar's domain accounted
#: for (test_every_basis_domain_has_a_book). Re-arm by moving the unit back to BOOK_UNITS.
RETIRED_BOOK_DOMAINS: dict[str, str] = {
    "mlb": "sibyl-paper-mlb.service retired 2026-11-28 (operator decision; monitoring.books)",
    "nhl": "sibyl-paper-nhl.service retired 2026-11-28 (operator decision; monitoring.books)",
}

#: The trip reasons a daily PAPER recovery may clear: the limits a new day resets.
#: Everything else (manual, ledger divergence, a supervisor pause, velocity, errors,
#: unknown, empty) is preserved for an operator (#2374 round 1). So is ``ruin``
#: (``kill_switch.RUIN_REASON``): it is measured against the bankroll, which a new day
#: does not reset, and ``rebase_for_paper_reset`` refuses it outright.
ELIGIBLE_REASONS = frozenset({"drawdown", "daily_loss"})

#: The job is a oneshot with TimeoutStartSec=180: one stop + start fits, two may not.
MAX_RESETS_PER_RUN = 1

#: The in-flight record (round 2): units this job stopped and has not yet seen back up
#: (`{unit: stopped-at UTC}`). Written before each stop, cleared only after a start
#: that left the unit active; a leftover entry is a book DOWN because of this job.
INFLIGHT_PATH = _REPO / "data" / "paper_killswitch_reset_inflight.json"


def _lock_path() -> Path:
    """The run lock, beside the in-flight record (round 3)."""
    return INFLIGHT_PATH.with_name(INFLIGHT_PATH.name + ".lock")


class _Budget:
    """This run's reset attempts. Taken inside the operational path, right before the
    record and the stop; once taken, spent whatever happens next."""

    def __init__(self, slots: int) -> None:
        self.left = slots

    def take(self) -> bool:
        if self.left <= 0:
            return False
        self.left -= 1
        return True

    def spend_all(self) -> None:
        self.left = 0


#: What `systemctl --user show` is asked for, per unit.
_SHOW_PROPERTIES = "LoadState,ActiveState,WorkingDirectory,ExecStart"
_ARGV = re.compile(r"argv\[\]=(.*?) ;")
#: A unit that has stopped: nothing is left to overwrite the checkpoint.
_STOPPED = frozenset({"inactive", "failed"})


class BookError(Exception):
    """A book cannot be located, is not paper, or a step of its reset failed."""

    def __init__(self, unit: str, why: str) -> None:
        super().__init__(f"{unit}: {why}")
        self.unit = unit
        self.why = why


@dataclass(frozen=True)
class Book:
    """One paper book, as its unit runs it."""

    unit: str
    domain: str
    config: Path
    #: None when the config declares no checkpoint_path: the book persists no switch.
    checkpoint: Path | None
    basis: Basis
    #: systemd's ActiveState when the book was located.
    active_state: str


def _show(unit: str) -> dict[str, str]:
    """`systemctl --user show` for one unit, as {property: value}."""
    done = subprocess.run(
        ["systemctl", "--user", "show", "-p", _SHOW_PROPERTIES, unit],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise BookError(unit, f"`systemctl --user show` failed: {done.stderr.strip()}")
    props: dict[str, str] = {}
    for line in done.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key] = value
    return props


def _flag(argv: Sequence[str], name: str) -> str | None:
    """The value of the LAST `--name value` or `--name=value`, or None: a repeated
    option resolves to its last occurrence, as `sibyl run`'s parser does."""
    found: str | None = None
    for i, arg in enumerate(argv):
        if arg == name:
            found = argv[i + 1] if i + 1 < len(argv) else None
        elif arg.startswith(name + "="):
            found = arg.split("=", 1)[1]
    return found


def _parse_run(argv: Sequence[str]) -> dict[str, Any]:
    """A `sibyl run` command line's parameters, by `sibyl run`'s OWN parser, STRICTLY.

    The command's own option definitions decide: a repeated option is its last
    occurrence (so `--paper`/`--no-paper` and `--config` resolve as the CLI resolves
    them), and an absent flag takes the command's own default. Anything `sibyl run`
    would refuse (an unknown option, a value on a flag such as `--paper=false`) raises
    ValueError, as does a line that is not `sibyl run` at all (round 2: resilient
    parsing read `--paper --unknown-option --no-paper` as paper).
    """
    import typer

    from sibyl.cli import app

    if len(argv) < 2 or argv[1] != "run":
        raise ValueError(f"not a `sibyl run` command line ({' '.join(argv[:2])!r})")
    command = typer.main.get_command(app).commands["run"]  # type: ignore[attr-defined]
    try:
        ctx = command.make_context("run", list(argv[2:]))
    except Exception as exc:  # noqa: BLE001 — typer vendors click, so not click's classes
        fmt = getattr(exc, "format_message", None)
        if callable(fmt):
            raise ValueError(f"`sibyl run` refuses it: {fmt()}") from exc
        raise ValueError(f"`sibyl run` would not run it ({type(exc).__name__}: {exc})") from exc
    return dict(ctx.params)


def locate(unit: str, show: Callable[[str], dict[str, str]] = _show) -> Book:
    """The book a unit runs: its config, checkpoint, domain and calendar.

    Raises BookError, naming the unit and the reason, when any of them cannot be
    established from the unit itself, or when the unit does not run paper mode.
    """
    from sibyl.config.loader import load_config

    props = show(unit)
    if props.get("LoadState") != "loaded":
        raise BookError(unit, f"unit is not loaded (LoadState={props.get('LoadState')!r})")
    match = _ARGV.search(props.get("ExecStart", ""))
    if match is None:
        raise BookError(unit, "its ExecStart carries no argv")
    argv = shlex.split(match.group(1))
    # PAPER, verified before anything else: this job clears a risk control.
    try:
        params = _parse_run(argv)
    except Exception as exc:  # noqa: BLE001 — ambiguous is refused, by name
        raise BookError(unit, f"its ExecStart is not verified paper: {exc}") from exc
    if not params.get("paper"):
        raise BookError(
            unit,
            "its ExecStart is not verified paper (`sibyl run` reads it as --no-paper): "
            "this job never touches a book it cannot verify as paper",
        )
    config, domain = params.get("config"), params.get("domain")
    if not config:
        raise BookError(unit, "its ExecStart passes no --config")
    if not domain:
        raise BookError(unit, "its ExecStart passes no --domain")
    workdir = props.get("WorkingDirectory", "")

    def anchored(path: str) -> Path:
        p = Path(path)
        if p.is_absolute():
            return p
        if not workdir:
            raise BookError(unit, f"relative path {path!r} and no WorkingDirectory")
        return Path(workdir) / p

    config_path = anchored(config)
    try:
        cfg = load_config(config_path)
    except Exception as exc:  # noqa: BLE001 — named, never swallowed
        raise BookError(unit, f"config {config_path} does not load: {exc}") from exc
    # The calendar the book's own switch runs on (risk_manager.py): a declared
    # `[risk] day_basis` wins over the domain table.
    try:
        basis = _resolve_day_basis(cfg.risk.day_basis) or _DOMAIN_BASIS.get(domain)
    except ValueError as exc:
        raise BookError(unit, str(exc)) from exc
    if basis is None:
        raise BookError(
            unit,
            f"no daily-loss day basis for domain {domain!r} and none declared in its "
            "config. Add it to _DOMAIN_BASIS in risk/kill_switch.py; a book the recovery "
            "job cannot place on a calendar is a book it can never un-halt.",
        )
    declared = cfg.trader.checkpoint_path
    return Book(
        unit=unit,
        domain=domain,
        config=config_path,
        checkpoint=anchored(declared) if declared else None,
        basis=basis,
        active_state=props.get("ActiveState", ""),
    )


def _day_has_rolled(stored: str, basis_day: str, domain: str) -> bool:
    """Has this book's own civil day moved past the one its halt was recorded on?

    Compared as (date, basis) rather than as raw strings. A lexicographic compare
    looks right and is not: an untagged legacy key ``"2026-09-08"`` sorts BEFORE
    ``"2026-09-08@KALSHI_ET"``, so the same day would read as rolled and this
    script would clear a live halt as a side effect of the migration.

    Refuses on a basis mismatch. Clearing a halt is the one thing this script does,
    and doing it from a day computed on somebody else's clock is the defect being
    fixed, not a recovery from it.
    """
    if not stored:
        return False
    have = KillSwitch._parse_day_key(stored)
    want = KillSwitch._parse_day_key(basis_day)
    if want is None:
        # We built this one; if it is malformed the caller is broken, not the file.
        logger.error("%s: computed day key %r is malformed — refusing to clear", domain, basis_day)
        return False
    if have is None:
        logger.warning(
            "%s: checkpoint day %r is not a well-formed day key — refusing to clear the "
            "halt. A key with no usable date compares lexicographically against a real "
            "one ('1xxx' sorts before '2026-09-09'), which would clear a live halt.",
            domain,
            stored,
        )
        return False
    if have[1] != want[1]:
        logger.warning(
            "%s: checkpoint day %r is on basis %s, not this book's %s — refusing to clear "
            "the halt. It clears on the next roll once the book has written a key on its "
            "own basis.",
            domain,
            stored,
            have[1],
            want[1],
        )
        return False
    # Dates, not strings. `<` is deliberate and `!=` would be wrong: a stored day
    # AHEAD of today (clock skew, a hand-edited checkpoint) must NOT clear a halt.
    return have[0] < want[0]


@dataclass(frozen=True)
class Decision:
    """What a run does to one book."""

    book: Book
    reset: bool
    #: Why the book is left alone; empty for a reset.
    why: str = ""
    #: The trip's reason as the checkpoint records it ("" when it records none).
    reason: str = ""
    #: The book's equity the rebase is seeded from (the tracker's).
    equity: int | None = None
    ks_before: dict[str, Any] | None = None
    ks_after: dict[str, Any] | None = None
    dd_before: dict[str, Any] | None = None
    dd_after: dict[str, Any] | None = None
    cash_before: Any = None
    #: Read from the checkpoint as it is (or would be) written, never assumed.
    cash_after: Any = None


def _read(book: Book) -> dict[str, Any]:
    assert book.checkpoint is not None
    if not book.checkpoint.is_file():
        raise BookError(
            book.unit, f"its config declares checkpoint {book.checkpoint}, which does not exist"
        )
    try:
        raw = json.loads(book.checkpoint.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise BookError(book.unit, f"checkpoint {book.checkpoint} is unreadable: {exc}") from exc
    if not isinstance(raw, dict):
        raise BookError(book.unit, f"checkpoint {book.checkpoint} is not a JSON object")
    return raw


def _plan(book: Book, basis_day: str) -> tuple[Decision, dict[str, Any] | None]:
    """The decision on the checkpoint alone (not the unit's state), and the checkpoint
    as it would be written. Writes nothing."""
    if book.checkpoint is None:
        return (
            Decision(
                book,
                False,
                "its config declares no checkpoint_path: the book persists no kill switch, "
                "so a restart clears its latch and there is nothing here to reset",
            ),
            None,
        )
    raw = _read(book)
    ks_state = raw.get("kill_switch") or {}
    if not ks_state:
        return Decision(book, False, "the checkpoint has no kill_switch section"), None
    if not ks_state.get("triggered"):
        return Decision(book, False, "not triggered"), None
    reason = str(ks_state.get("trigger_reason") or "")
    if reason not in ELIGIBLE_REASONS:
        return (
            Decision(
                book,
                False,
                f"triggered for {reason!r}, which is not a daily paper limit (only "
                f"{' and '.join(sorted(ELIGIBLE_REASONS))} are recovered here): preserved "
                "for an operator",
                reason=reason,
            ),
            None,
        )
    stored = ks_state.get("current_day", "")
    if not _day_has_rolled(stored, basis_day, book.unit):
        return (
            Decision(
                book,
                False,
                f"triggered for {reason!r} on {stored!r}, and this book's day {basis_day!r} "
                "is not past it (or the stored key is not comparable: see any warning above)",
                reason=reason,
            ),
            None,
        )
    # The book's equity, not the switch's `current_equity_cents`: that is the value at
    # the trip, and it goes stale while the book is halted.
    equity = PnLTracker.from_checkpoint(book.checkpoint).total_equity_cents
    if equity <= 0:
        raise BookError(book.unit, f"refusing to reset with non-positive equity {equity}")
    # The paper-mode rebase clears the trip BEFORE any equity comparison, so the
    # trigger path is never entered (PM #6: the old restore→update→reset sequence
    # re-tripped and persisted a phantom trip event). `basis=` is load-bearing: the
    # rebase refuses a day key that is not on this switch's own basis. The switch is
    # restored from the checkpoint first, so its journal line reports the true state.
    ks = KillSwitch(initial_equity_cents=equity, domain=book.domain, basis=book.basis)
    ks.restore_state(ks_state)
    ks.rebase_for_paper_reset(equity, basis_day=basis_day)
    dd_before = raw.get("drawdown")
    dm = DrawdownMonitor(initial_equity_cents=equity)
    dm.restore_state(dd_before or {})
    dm.record_equity(equity)
    dm.reset()  # public reset rebaselines the peak and zeros max_dd
    planned = {**raw, "kill_switch": ks.snapshot_state(), "drawdown": dm.snapshot_state()}
    return (
        Decision(
            book,
            True,
            reason=reason,
            equity=equity,
            ks_before=dict(ks_state),
            ks_after=planned["kill_switch"],
            dd_before=dd_before,
            dd_after=planned["drawdown"],
            cash_before=raw.get("cash_cents"),
            cash_after=planned.get("cash_cents"),
        ),
        planned,
    )


def decide(book: Book, basis_day: str) -> tuple[Decision, dict[str, Any] | None]:
    """What a real run would do to this book now: the checkpoint's decision, then the
    unit's state. Writes nothing."""
    decision, planned = _plan(book, basis_day)
    if not decision.reset:
        return decision, planned
    state = book.active_state
    tag = f"trigger_reason {decision.reason!r}"
    if state in _STOPPED:
        why = f"unit {state}: not reset (whoever stopped it decides); {tag}"
    elif state != "active":
        why = (
            f"unit {state or 'in no known state'}: mid-transition, skipped; the next run "
            f"retries; {tag}"
        )
    else:
        return decision, planned
    return Decision(book, False, why, reason=decision.reason), None


def _write(book: Book, planned: dict[str, Any]) -> None:
    """Write the planned checkpoint atomically: a temp file, then os.replace. On any
    failure the original is left byte-identical and the temp file is removed."""
    assert book.checkpoint is not None
    tmp = book.checkpoint.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(planned, indent=2))
        os.replace(tmp, book.checkpoint)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _inflight() -> dict[str, str]:
    """The in-flight record: {unit: stopped-at}. Raises when it cannot be read."""
    if not INFLIGHT_PATH.exists():
        return {}
    data = json.loads(INFLIGHT_PATH.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{INFLIGHT_PATH} is not a JSON object")
    return {str(k): str(v) for k, v in data.items()}


def _inflight_save(data: dict[str, str]) -> None:
    """Write the record atomically; an empty record removes the file."""
    if not data:
        INFLIGHT_PATH.unlink(missing_ok=True)
        _fsync_dir(INFLIGHT_PATH.parent)
        return
    INFLIGHT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = INFLIGHT_PATH.with_suffix(".tmp")
    with tmp.open("w") as handle:
        handle.write(json.dumps(data, indent=2, sort_keys=True))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, INFLIGHT_PATH)
    # The rename is durable only once the directory is: a host crash must not lose the
    # record of a unit this job has stopped (round 3).
    _fsync_dir(INFLIGHT_PATH.parent)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mark(unit: str) -> None:
    data = _inflight()
    data[unit] = datetime.now(UTC).isoformat(timespec="seconds")
    _inflight_save(data)


def _unmark(unit: str) -> None:
    data = _inflight()
    if data.pop(unit, None) is not None:
        _inflight_save(data)


def _state(unit: str, show: Callable[[str], dict[str, str]]) -> str:
    try:
        return show(unit).get("ActiveState", "")
    except Exception:  # noqa: BLE001 — an unreadable state is not a confirmed one
        return ""


def _systemctl(run: Callable[..., Any], verb: str, unit: str) -> int:
    done = run(["systemctl", "--user", verb, unit], check=False, capture_output=True, text=True)
    return int(getattr(done, "returncode", 1))


def reset_book(
    book: Book,
    basis_day: str,
    *,
    dry_run: bool,
    run: Callable[..., Any] | None = None,
    show: Callable[[str], dict[str, str]] | None = None,
    budget: _Budget | None = None,
) -> Decision:
    """Decide, and unless this is a dry run, act. Returns what was (or would be) done.

    The run's one attempt is taken HERE, immediately before the record and the stop,
    so no path stops a unit without it (round 3); with none left, the book is deferred.

    Raises BookError when the stop does not complete (nothing written), when the
    write fails, or when the unit does not come back up.
    """
    run = run or subprocess.run
    show = show or _show
    budget = budget if budget is not None else _Budget(MAX_RESETS_PER_RUN)
    decision, _ = decide(book, basis_day)
    if not decision.reset:
        return decision
    if not budget.take():
        return Decision(
            book,
            False,
            f"eligible (trigger_reason {decision.reason!r}), deferred to the next run: one "
            "reset attempt per run (the job's TimeoutStartSec=180 covers one stop + start)",
            reason=decision.reason,
        )
    if dry_run:
        return decision
    tag = f"[trigger_reason {decision.reason!r}]"
    # The in-flight record goes down BEFORE the stop, so a job killed past this point
    # leaves a trace the next run acts on. If it cannot be written, nothing is stopped.
    try:
        _mark(book.unit)
    except Exception as exc:  # noqa: BLE001 — fail closed, by name
        raise BookError(
            book.unit,
            f"the in-flight record cannot be written, so nothing was stopped: {exc} {tag}",
        ) from exc
    # Stop the trader so its in-memory checkpoint cannot race the write. A stop that
    # did not complete blocks the write: a trader still running overwrites the reset
    # with its next checkpoint (reproduced on copies of gmk's checkpoints, 3 s later).
    rc = _systemctl(run, "stop", book.unit)
    state = _state(book.unit, show)
    if rc != 0 or state not in _STOPPED:
        why = f"the stop did not complete (rc={rc}, ActiveState={state!r}): nothing written"
        if state in _STOPPED:
            why += "; " + (_start(book.unit, run, show) or "started the unit again")
        elif state == "active":
            _unmark(book.unit)  # still running: nothing of this job's to recover
        raise BookError(book.unit, f"{why} {tag}")
    failure: str | None = None
    written = False
    try:
        # The trader writes a final checkpoint on stop: decide again on what it left.
        decision, planned = _plan(book, basis_day)
        if decision.reset:
            assert planned is not None
            _write(book, planned)
            written = True
    except Exception as exc:  # noqa: BLE001 — reported with the start's outcome below
        failure = f"the reset failed, nothing written: {exc}"
    start_failure = _start(book.unit, run, show)
    if failure or start_failure:
        parts = [p for p in (failure, start_failure) if p]
        if start_failure and written:
            parts.append("the reset WAS written")
        raise BookError(book.unit, "; ".join(parts) + f" {tag}")
    return decision


def _start(unit: str, run: Callable[..., Any], show: Callable[[str], dict[str, str]]) -> str | None:
    """Start the unit; None when it came back ACTIVE (and its in-flight record is
    cleared), else what went wrong (and the record stays for the next run)."""
    rc = _systemctl(run, "start", unit)
    state = _state(unit, show)
    if rc == 0 and state == "active":
        _unmark(unit)
        return None
    return f"the start failed (rc={rc}, ActiveState={state!r}): the book is DOWN"


def describe(decision: Decision, *, dry_run: bool) -> str:
    """One line per book: what changed (or would), or why nothing does."""
    book = decision.book
    if not decision.reset:
        return f"{book.unit}: nothing to do — {decision.why}"
    b, a = decision.ks_before or {}, decision.ks_after or {}
    db, da = decision.dd_before or {}, decision.dd_after or {}

    def move(key: str, before: dict[str, Any], after: dict[str, Any]) -> str:
        return f"{key} {before.get(key)}→{after.get(key)}"

    if decision.cash_before == decision.cash_after:
        cash = f"cash {decision.cash_before}→{decision.cash_after}, unchanged: no _BANKROLL_ row"
    else:  # pragma: no cover - the write never touches cash; say so loudly if it ever did
        cash = f"cash {decision.cash_before}→{decision.cash_after} CHANGED"
    unit_line = "would stop + start the unit" if dry_run else "stopped + started the unit"
    return (
        f"{book.unit}: {'WOULD RESET (dry run)' if dry_run else 'RESET'} — "
        f"trigger_reason {decision.reason!r}; "
        f"checkpoint {book.checkpoint} (config {book.config}); "
        f"{move('triggered', b, a)}; {move('peak_equity_cents', b, a)}; "
        f"{move('current_equity_cents', b, a)}; {move('day_start_equity_cents', b, a)}; "
        f"{move('current_day', b, a)}; drawdown {move('peak_equity_cents', db, da)}, "
        f"{move('max_drawdown_pct', db, da)}; seeded from the book's equity "
        f"{decision.equity}; {cash}; {unit_line}"
    )


def _recover(
    unit: str,
    since: str,
    *,
    dry_run: bool,
    run: Callable[..., Any],
    show: Callable[[str], dict[str, str]],
) -> bool | None:
    """Act on one leftover in-flight record. None: the unit is active again and the
    record is cleared. True: it is still DOWN. False: it was down and is started."""
    state = _state(unit, show)
    if state == "active":
        if not dry_run:
            _unmark(unit)
        logger.warning("%s: was stopped by a reset at %s and is active again", unit, since)
        return None
    if dry_run:
        logger.error(
            "%s: was stopped by a reset at %s and is DOWN (ActiveState=%r): a real run starts it",
            unit,
            since,
            state,
        )
        return True
    problem = _start(unit, run, show)
    if problem is None:
        logger.error(
            "%s: was stopped by a reset at %s and was DOWN: started it, now active", unit, since
        )
        return False
    logger.error("%s: was stopped by a reset at %s and is DOWN: %s", unit, since, problem)
    return True


def main(
    argv: Sequence[str] | None = None,
    now: datetime | None = None,
    show: Callable[[str], dict[str, str]] | None = None,
    run: Callable[..., Any] | None = None,
) -> int:
    """Visit every book once, at ONE instant, and reset at most one whose day rolled.

    ``now`` is the clock seam. It exists for the test that drives this entry
    point at a frozen evening instant: without it the test could only read the
    real clock, and the mutation it exists to kill — ``now.date()`` in place of
    ``civil_day(now, basis)`` — differs from the real answer for only the four or
    five hours a day when the UTC and Eastern dates disagree. A guard that is red
    one run in five is a lottery, not a guard. Production passes nothing.
    ``show`` and ``run`` are the systemctl seams, for the same reason.

    Returns 1 when any book could not be located, is not paper, or failed a step of
    its reset (each named on stderr), after visiting every other book; 0 otherwise.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="write nothing, stop nothing; print what a real run would change, per book",
    )
    args = parser.parse_args(argv)
    import fcntl

    # ONE run at a time (round 3): the timer's and a manual run must not interleave.
    lock_path = _lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.warning(
                "another reset run holds the lock %s: this run touches nothing", lock_path
            )
            return 0
        try:
            return _run(args, now=now, show=show, run=run)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _run(
    args: argparse.Namespace,
    *,
    now: datetime | None,
    show: Callable[[str], dict[str, str]] | None,
    run: Callable[..., Any] | None,
) -> int:
    """One run, under the lock."""
    # Per-book civil day, not one UTC day for everyone.
    #
    # This script CLEARS a triggered halt, so its clock and the kill switch's clock
    # are one control. When they disagree the machine un-halts mid-session: at
    # 00:05 UTC — verified on the host as 20:06 EDT — a book halted at 19:00 ET for
    # exhausting its daily budget was resuming into the same evening slate with a
    # fresh one.
    #
    # The timer fires hourly and this skip does the work, because the bases roll
    # at different instants (ET midnight, UTC midnight, 17:00 CT) and no single
    # OnCalendar can express all three without drifting from the table.
    now = now or datetime.now(UTC)
    show = show or _show
    run = run or subprocess.run
    errors = 0
    budget = _Budget(MAX_RESETS_PER_RUN)
    # Never a book left down silently (round 2). A leftover in-flight record means this
    # job stopped the unit and never saw it back up: start it now, say so, and exit 1
    # until it is active. A start issued here spends this run's attempt.
    down: set[str] = set()
    try:
        inflight = _inflight()
    except Exception as exc:  # noqa: BLE001 — unreadable: fail closed, no reset this run
        errors += 1
        budget.spend_all()
        logger.error(
            "the in-flight record %s is unreadable (%s): no reset this run", INFLIGHT_PATH, exc
        )
        inflight = {}
    for unit, since in sorted(inflight.items()):
        # One unit's failure never skips the rest (round 3): each is logged and counted.
        try:
            down_now = _recover(unit, since, dry_run=args.dry_run, run=run, show=show)
        except Exception as exc:  # noqa: BLE001 — named, and the other records still run
            errors += 1
            budget.spend_all()
            down.add(unit)
            logger.error("%s: recovering it failed: %s", unit, exc)
            continue
        if down_now is None:
            continue  # active again: cleared
        errors += 1
        budget.spend_all()
        if down_now:
            down.add(unit)
    for unit in BOOK_UNITS:
        if unit in down:
            continue  # named above; "whoever stopped it decides" is not for a unit WE stopped
        try:
            book = locate(unit, show)
            basis_day = f"{civil_day(now, book.basis).isoformat()}@{book.basis.name}"
            first = decide(book, basis_day)[0]
            if not first.reset:
                # Reported as it stands: never handed to the operational path, which
                # would read the checkpoint again (round 3: a book that flipped between
                # the two reads was stopped without a slot).
                print(describe(first, dry_run=args.dry_run), flush=True)
                continue
            decision = reset_book(
                book, basis_day, dry_run=args.dry_run, run=run, show=show, budget=budget
            )
        except BookError as exc:
            errors += 1
            logger.error("%s", exc)
            continue
        except Exception as exc:  # noqa: BLE001 — named, and the other books still run
            errors += 1
            logger.error("%s: reset failed: %s", unit, exc)
            continue
        print(describe(decision, dry_run=args.dry_run), flush=True)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
