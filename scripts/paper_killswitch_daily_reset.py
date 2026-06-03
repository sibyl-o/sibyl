"""Reset latched paper-trader kill switches at the UTC day boundary.

Runs daily at 00:05 UTC via sibyl-paper-killswitch-reset.timer.

KillSwitch.reset() exists but has no automated caller — by design (see
kill_switch.py:H6) the switch latches indefinitely after a trip and
requires manual operator reset. This is correct for live trading but
wrong for paper-mode flywheel feeders: a tripped switch starves the
online-learning loop. This script makes paper-mode traders auto-recover
at the UTC day boundary so settlement events keep flowing.

Logic per state file:
    IF kill_switch.triggered == true AND kill_switch.current_day < today:
      1. systemctl --user stop sibyl-paper-{domain}.service
         (prevent in-memory state from clobbering our edit on next checkpoint)
      2. construct PnLTracker.from_checkpoint → KillSwitch + DrawdownMonitor
         seeded from current state
      3. call ks.reset() and dm.reset() — uses the public APIs that already
         encode the right semantics
      4. write back via PnLTracker.save_checkpoint
      5. systemctl --user start sibyl-paper-{domain}.service

Skips silently when:
    - state file missing
    - kill_switch key absent (old-style state files)
    - already untripped
    - already on today's day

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
_THIS = Path(__file__).resolve()
_REPO = _THIS.parent.parent  # /home/sibyl/sibyl/
sys.path.insert(0, str(_REPO / "src"))

from sibyl.monitoring.pnl_tracker import PnLTracker  # noqa: E402
from sibyl.risk.drawdown_monitor import DrawdownMonitor  # noqa: E402
from sibyl.risk.kill_switch import KillSwitch  # noqa: E402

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
DOMAINS = ("crypto", "economics", "nhl", "mlb", "weather", "equities", "futures")


def _reset_one(domain: str, today_utc: str) -> None:  # noqa: PLR0915
    """Reset a single paper trader's kill switch + drawdown state."""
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
    if not ks_day or ks_day >= today_utc:
        return  # already today (or future, defensively)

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
        ks = KillSwitch(initial_equity_cents=current_equity)
        ks.rebase_for_paper_reset(current_equity, today_utc=today_utc)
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


def main() -> int:
    today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
    for domain in DOMAINS:
        _reset_one(domain, today_utc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
