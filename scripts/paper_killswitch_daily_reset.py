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

Per book, IF its checkpoint's kill_switch is triggered AND the stored day key is on
this book's basis AND its date is before this book's current civil day:
  1. stop the unit, if it was active (an INACTIVE unit was stopped on purpose: it
     is never started by this job);
  2. re-read the checkpoint (the trader writes a final one on stop);
  3. rebase the kill switch with the paper-mode rebase
     (``KillSwitch.rebase_for_paper_reset``) at the book's equity, and reset the
     DrawdownMonitor at the same equity;
  4. write back ONLY the ``kill_switch`` and ``drawdown`` sections, atomically;
  5. start the unit again, if it was active.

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
initial equity, cash and realized P&L, and none of them moves.

``--dry-run`` writes nothing and stops nothing. It prints, per book, what a real run
would change (triggered, peak, current and day-start equity, the day key, the
drawdown peak, the unit's stop/start), and an explicit line for every book it would
leave alone and why.

Leaves a book alone, with a line saying why, when:
    - its config declares no ``checkpoint_path`` (the book persists no kill switch;
      a restart clears its in-memory latch)
    - the checkpoint has no kill_switch section (old-style state files)
    - it is not triggered
    - it is still on this book's current day
    - the stored day key carries a different basis, or no basis at all (a
      pre-migration checkpoint). It resolves itself on the next roll, once the
      book has written a tagged key.

A book it cannot LOCATE is a loud error naming the book, never a silent skip: a
unit that is not loaded, an ExecStart with no ``--config`` or ``--domain``, a config
that does not load, a domain with no day basis, or a declared checkpoint that is
missing or unreadable. So is a reset that fails. Every other book is still visited,
and the run exits 1.
"""

from __future__ import annotations

import argparse
import json
import logging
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
# triggered for days (5.5d on a self-healed reconciliation_escalation trip) because
# the hourly scrubber's file-only clear is clobbered by the running trader's
# checkpoint. The weather ensemble and the futures commodity book were never
# visited at all until #2374.
BOOK_UNITS = (
    "sibyl-paper-crypto.service",
    "sibyl-paper-economics.service",
    "sibyl-paper-nfl.service",
    "sibyl-paper-nhl.service",
    "sibyl-paper-mlb.service",
    "sibyl-paper-weather.service",
    "sibyl-paper-weather-ensemble.service",
    "sibyl-paper-equities.service",
    "sibyl-paper-futures.service",
    "sibyl-paper-futures-commodity.service",
)

#: What `systemctl --user show` is asked for, per unit.
_SHOW_PROPERTIES = "LoadState,ActiveState,WorkingDirectory,ExecStart"
_ARGV = re.compile(r"argv\[\]=(.*?) ;")


class BookNotLocated(Exception):
    """A book's checkpoint, calendar or unit cannot be established from what it runs."""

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
    active: bool


def _show(unit: str) -> dict[str, str]:
    """`systemctl --user show` for one unit, as {property: value}."""
    done = subprocess.run(
        ["systemctl", "--user", "show", "-p", _SHOW_PROPERTIES, unit],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise BookNotLocated(unit, f"`systemctl --user show` failed: {done.stderr.strip()}")
    props: dict[str, str] = {}
    for line in done.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key] = value
    return props


def _flag(argv: Sequence[str], name: str) -> str | None:
    """The value of `--name value` or `--name=value`, or None."""
    for i, arg in enumerate(argv):
        if arg == name:
            return argv[i + 1] if i + 1 < len(argv) else None
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def locate(unit: str, show: Callable[[str], dict[str, str]] = _show) -> Book:
    """The book a unit runs: its config, checkpoint, domain and calendar.

    Raises BookNotLocated, naming the unit and the reason, when any of them cannot be
    established from the unit itself.
    """
    from sibyl.config.loader import load_config

    props = show(unit)
    if props.get("LoadState") != "loaded":
        raise BookNotLocated(unit, f"unit is not loaded (LoadState={props.get('LoadState')!r})")
    match = _ARGV.search(props.get("ExecStart", ""))
    if match is None:
        raise BookNotLocated(unit, "its ExecStart carries no argv")
    argv = shlex.split(match.group(1))
    config, domain = _flag(argv, "--config"), _flag(argv, "--domain")
    if not config:
        raise BookNotLocated(unit, "its ExecStart passes no --config")
    if not domain:
        raise BookNotLocated(unit, "its ExecStart passes no --domain")
    workdir = props.get("WorkingDirectory", "")

    def anchored(path: str) -> Path:
        p = Path(path)
        if p.is_absolute():
            return p
        if not workdir:
            raise BookNotLocated(unit, f"relative path {path!r} and no WorkingDirectory")
        return Path(workdir) / p

    config_path = anchored(config)
    try:
        cfg = load_config(config_path)
    except Exception as exc:  # noqa: BLE001 — named, never swallowed
        raise BookNotLocated(unit, f"config {config_path} does not load: {exc}") from exc
    # The calendar the book's own switch runs on (risk_manager.py): a declared
    # `[risk] day_basis` wins over the domain table.
    try:
        basis = _resolve_day_basis(cfg.risk.day_basis) or _DOMAIN_BASIS.get(domain)
    except ValueError as exc:
        raise BookNotLocated(unit, str(exc)) from exc
    if basis is None:
        raise BookNotLocated(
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
        active=props.get("ActiveState") == "active",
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
    #: The book's equity the rebase is seeded from (the tracker's).
    equity: int | None = None
    ks_before: dict[str, Any] | None = None
    ks_after: dict[str, Any] | None = None
    dd_before: dict[str, Any] | None = None
    dd_after: dict[str, Any] | None = None


def _read(book: Book) -> dict[str, Any]:
    assert book.checkpoint is not None
    if not book.checkpoint.is_file():
        raise BookNotLocated(
            book.unit, f"its config declares checkpoint {book.checkpoint}, which does not exist"
        )
    try:
        raw = json.loads(book.checkpoint.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise BookNotLocated(
            book.unit, f"checkpoint {book.checkpoint} is unreadable: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise BookNotLocated(book.unit, f"checkpoint {book.checkpoint} is not a JSON object")
    return raw


def decide(book: Book, basis_day: str) -> tuple[Decision, dict[str, Any] | None]:
    """What a real run would do to this book, from its checkpoint as it stands now.

    Returns the decision and the checkpoint it was made on. Writes nothing.
    """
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
        return Decision(book, False, "the checkpoint has no kill_switch section"), raw
    if not ks_state.get("triggered"):
        return Decision(book, False, "not triggered"), raw
    stored = ks_state.get("current_day", "")
    if not _day_has_rolled(stored, basis_day, book.unit):
        return (
            Decision(
                book,
                False,
                f"triggered on {stored!r}, and this book's day {basis_day!r} is not past it "
                "(or the stored key is not comparable: see any warning above)",
            ),
            raw,
        )
    # The book's equity, not the switch's `current_equity_cents`: that is the value at
    # the trip, and it goes stale while the book is halted.
    equity = PnLTracker.from_checkpoint(book.checkpoint).total_equity_cents
    if equity <= 0:
        raise BookNotLocated(book.unit, f"refusing to reset with non-positive equity {equity}")
    # The paper-mode rebase clears the trip BEFORE any equity comparison, so the
    # trigger path is never entered (PM #6: the old restore→update→reset sequence
    # re-tripped and persisted a phantom trip event). `basis=` is load-bearing: the
    # rebase refuses a day key that is not on this switch's own basis.
    ks = KillSwitch(initial_equity_cents=equity, domain=book.domain, basis=book.basis)
    ks.rebase_for_paper_reset(equity, basis_day=basis_day)
    dd_before = raw.get("drawdown")
    dm = DrawdownMonitor(initial_equity_cents=equity)
    dm.restore_state(dd_before or {})
    dm.record_equity(equity)
    dm.reset()  # public reset rebaselines the peak and zeros max_dd
    return (
        Decision(
            book,
            True,
            equity=equity,
            ks_before=dict(ks_state),
            ks_after=ks.snapshot_state(),
            dd_before=dd_before,
            dd_after=dm.snapshot_state(),
        ),
        raw,
    )


def _write(book: Book, raw: dict[str, Any], decision: Decision) -> None:
    """Rewrite ONLY the kill_switch and drawdown sections, atomically."""
    assert book.checkpoint is not None
    raw["kill_switch"] = decision.ks_after
    raw["drawdown"] = decision.dd_after
    tmp = book.checkpoint.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, indent=2))
    tmp.rename(book.checkpoint)


def reset_book(
    book: Book,
    basis_day: str,
    *,
    dry_run: bool,
    run: Callable[..., Any] | None = None,
) -> Decision:
    """Decide, and unless this is a dry run, act. Returns what was (or would be) done."""
    run = run or subprocess.run
    decision, _ = decide(book, basis_day)
    if not decision.reset or dry_run:
        return decision
    # Stop the trader so its in-memory checkpoint cannot race the write. An INACTIVE
    # unit was stopped deliberately: it is neither stopped nor started here.
    if book.active:
        run(["systemctl", "--user", "stop", book.unit], check=False, capture_output=True)
    try:
        # The trader writes a final checkpoint on stop: decide again on what it left.
        decision, raw = decide(book, basis_day)
        if decision.reset:
            assert raw is not None
            _write(book, raw, decision)
    finally:
        if book.active:
            run(["systemctl", "--user", "start", book.unit], check=False, capture_output=True)
    return decision


def describe(decision: Decision, *, dry_run: bool) -> str:
    """One line per book: what changed (or would), or why nothing does."""
    book = decision.book
    if not decision.reset:
        return f"{book.unit}: nothing to do — {decision.why}"
    b, a = decision.ks_before or {}, decision.ks_after or {}
    db, da = decision.dd_before or {}, decision.dd_after or {}

    def move(key: str, before: dict[str, Any], after: dict[str, Any]) -> str:
        return f"{key} {before.get(key)}→{after.get(key)}"

    if book.active:
        unit_line = "would stop + start the unit" if dry_run else "stopped + started the unit"
    else:
        unit_line = "the unit is not active: never started by this job"
    return (
        f"{book.unit}: {'WOULD RESET (dry run)' if dry_run else 'RESET'} — "
        f"checkpoint {book.checkpoint} (config {book.config}); "
        f"{move('triggered', b, a)}; {move('peak_equity_cents', b, a)}; "
        f"{move('current_equity_cents', b, a)}; {move('day_start_equity_cents', b, a)}; "
        f"{move('current_day', b, a)}; drawdown {move('peak_equity_cents', db, da)}, "
        f"{move('max_drawdown_pct', db, da)}; seeded from the book's equity "
        f"{decision.equity}; cash untouched, no _BANKROLL_ row; {unit_line}"
    )


def main(
    argv: Sequence[str] | None = None,
    now: datetime | None = None,
    show: Callable[[str], dict[str, str]] | None = None,
    run: Callable[..., Any] | None = None,
) -> int:
    """Visit every book once, at ONE instant, and reset the ones whose day rolled.

    ``now`` is the clock seam. It exists for the test that drives this entry
    point at a frozen evening instant: without it the test could only read the
    real clock, and the mutation it exists to kill — ``now.date()`` in place of
    ``civil_day(now, basis)`` — differs from the real answer for only the four or
    five hours a day when the UTC and Eastern dates disagree. A guard that is red
    one run in five is a lottery, not a guard. Production passes nothing.
    ``show`` and ``run`` are the systemctl seams, for the same reason.

    Returns 1 when any book could not be located or reset (each named on stderr),
    after visiting every other book; 0 otherwise.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="write nothing, stop nothing; print what a real run would change, per book",
    )
    args = parser.parse_args(argv)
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
    errors = 0
    for unit in BOOK_UNITS:
        try:
            book = locate(unit, show or _show)
            basis_day = f"{civil_day(now, book.basis).isoformat()}@{book.basis.name}"
            decision = reset_book(book, basis_day, dry_run=args.dry_run, run=run)
        except BookNotLocated as exc:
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
