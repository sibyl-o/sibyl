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

Logic per state file:
    IF kill_switch.triggered == true AND the stored day key is on this book's
    basis AND its date is before this book's current civil day:
      1. systemctl --user stop sibyl-paper-{domain}.service
         (prevent in-memory state from clobbering our edit on next checkpoint)
      2. construct PnLTracker.from_checkpoint → KillSwitch + DrawdownMonitor
         seeded from current state
      3. call ks.reset() and dm.reset() — uses the public APIs that already
         encode the right semantics
      4. write back via PnLTracker.save_checkpoint
      5. systemctl --user start sibyl-paper-{domain}.service

Skips when:
    - state file missing
    - kill_switch key absent (old-style state files)
    - already untripped
    - already on this book's current day
    - the stored day key carries a different basis, or no basis at all (a
      pre-migration checkpoint). That case is NOT silent: it prints, because
      declining to clear a halt is a decision an operator should see. It
      resolves itself on the next roll, once the book has written a tagged key.

Exits 0 unconditionally — never block the timer chain on per-domain
errors (one bad file shouldn't stop the others).
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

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

logging.basicConfig(
    format="paper_killswitch_reset: %(message)s",
    level=logging.INFO,
    stream=sys.stderr,
)
logger = logging.getLogger(__name__)

DATA_DIR = _REPO / "data"
# "futures" was missing here, so a futures paper kill-switch latch never got the
# durable stop→rebase→restart reset — it sat triggered for days (e.g. 5.5d on a
# self-healed reconciliation_escalation trip) because the hourly scrubber's
# file-only clear is clobbered by the running trader's checkpoint.
# Every name here must appear in `_DOMAIN_BASIS`, or the book is visited and
# skipped: a domain the recovery job cannot place on a calendar is one it can
# never un-halt. Pinned by test_every_domain_it_visits_has_a_declared_basis.
#
# `nfl` has no paper state file on the current host, but it IS in the basis table,
# and two lists in two files with no coupling is exactly how they drift.
DOMAINS = ("crypto", "economics", "nfl", "nhl", "mlb", "weather", "equities", "futures")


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


def _reset_one(domain: str, basis: Basis, basis_day: str) -> None:  # noqa: PLR0915
    """Reset a single paper trader's kill switch + drawdown state.

    Takes the ``basis`` as well as the day it produced. The switch built below
    has to run on the SAME calendar as the key being written into it, and a
    ``KillSwitch`` with no domain silently runs on ``INTERNAL_UTC`` — which is
    how this script spent its first version unable to complete a single reset.
    """
    state_file = DATA_DIR / f"paper_{domain}_state.json"
    if not state_file.is_file():
        return

    try:
        raw = json.loads(state_file.read_text())
    except (json.JSONDecodeError, OSError):
        logger.warning("%s: cannot read state file, skipping", domain)
        return

    ks_state = raw.get("kill_switch") or {}
    if not ks_state.get("triggered"):
        return

    ks_day = ks_state.get("current_day", "")
    if not _day_has_rolled(ks_day, basis_day, domain):
        return

    service = f"sibyl-paper-{domain}.service"
    current_equity = ks_state.get("current_equity_cents") or raw.get("cash_cents", 0)
    if current_equity <= 0:
        logger.warning("%s: refusing to reset with non-positive equity %d", domain, current_equity)
        return

    # Stop the trader so its in-memory checkpoint can't race our write.
    subprocess.run(
        ["systemctl", "--user", "stop", service],
        check=False,
        capture_output=True,
    )

    try:
        # Reload via the canonical loader so positions/pnl_history come back
        # exactly as they were — we only mutate kill_switch + drawdown.
        tracker = PnLTracker.from_checkpoint(state_file)
        aux = tracker.auxiliary_state
        dd_aux = aux.get("drawdown") or {}

        # PM #6 fix: use the atomic rebase API instead of the previous
        # 3-call sequence (restore_state → update_equity → reset → manual
        # snapshot override). The old sequence could re-trip inside
        # update_equity() because the restored peak was the same peak that
        # had caused the original trip — drawdown from peak still exceeded
        # the threshold, _trigger() fired, _persist_trip() wrote a fresh
        # row to sibyl_events, then reset() cleared in-memory _triggered
        # while leaving the freshly-persisted trip event in PG. Result: a
        # phantom trip event every 00:05 UTC for every paper domain.
        # rebase_for_paper_reset() clears triggered BEFORE any equity
        # comparison, so the trigger path is never entered during reset.
        # `basis=` is load-bearing, not tidiness: rebase_for_paper_reset refuses a
        # day key that is not on this switch's own basis, and a domain-less
        # KillSwitch defaults to INTERNAL_UTC. Omitting it makes every reset raise
        # into the bare `except` below, log a warning, and restart the book still
        # halted -- a permanent halt whose only symptom is a journal line.
        ks = KillSwitch(initial_equity_cents=current_equity, basis=basis)
        ks.rebase_for_paper_reset(current_equity, basis_day=basis_day)
        ks_snap = ks.snapshot_state()

        dm = DrawdownMonitor(initial_equity_cents=current_equity)
        dm.restore_state(dd_aux)
        dm.record_equity(current_equity)
        dm.reset()  # public reset already rebaselines peak + zeros max_dd

        tracker.save_checkpoint(
            state_file,
            kill_switch_state=ks_snap,
            drawdown_state=dm.snapshot_state(),
            tracked_orders=aux.get("tracked_orders"),
        )
        logger.info(
            "%s: reset (was tripped on %s, equity=$%.2f)",
            domain,
            ks_day,
            current_equity / 100,
        )
    except Exception as exc:  # noqa: BLE001 — never block the loop
        logger.warning("%s: reset failed: %s", domain, exc)
    finally:
        # Always restart the trader, even if reset failed — we already stopped it.
        subprocess.run(
            ["systemctl", "--user", "start", service],
            check=False,
            capture_output=True,
        )


def main(now: datetime | None = None) -> int:
    """Visit every book once, at ONE instant, and reset the ones whose day rolled.

    ``now`` is the clock seam. It exists for the test that drives this entry
    point at a frozen evening instant: without it the test could only read the
    real clock, and the mutation it exists to kill — ``now.date()`` in place of
    ``civil_day(now, basis)`` — differs from the real answer for only the four or
    five hours a day when the UTC and Eastern dates disagree. A guard that is red
    one run in five is a lottery, not a guard. Production passes nothing.
    """
    # Per-book civil day, not one UTC day for everyone.
    #
    # This script CLEARS a triggered halt, so its clock and the kill switch's clock
    # are one control. When they disagree the machine un-halts mid-session: at
    # 00:05 UTC — verified on the host as 20:06 EDT — a book halted at 19:00 ET for
    # exhausting its daily budget was resuming into the same evening slate with a
    # fresh one.
    #
    # The timer now fires hourly and this skip does the work, because the bases roll
    # at different instants (ET midnight, UTC midnight, 17:00 CT) and no single
    # OnCalendar can express all three without drifting from the table.
    now = now or datetime.now(UTC)
    for domain in DOMAINS:
        basis = _DOMAIN_BASIS.get(domain)
        if basis is None:
            logger.error(
                "%s: no daily-loss day basis declared for this domain — skipping. Add it "
                "to _DOMAIN_BASIS in risk/kill_switch.py; a book the recovery job cannot "
                "place on a calendar is a book it can never un-halt.",
                domain,
            )
            continue
        _reset_one(domain, basis, f"{civil_day(now, basis).isoformat()}@{basis.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
