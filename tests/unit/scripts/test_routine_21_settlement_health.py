"""Smoke tests for routine 21 (settlement-stream-health).

Shell-only routine that wraps a small Python helper. The contract:

  1. Script passes `bash -n` (parse-clean).
  2. Script is executable.
  3. Script uses `set -euo pipefail`.
  4. Script sources `_lib_lessons.sh`.
  5. Crontab.txt registers the script at the spec'd cadence (daily 11:00 UTC).

We do NOT exercise the live PG / Telegram / lessons-emit paths — the
embedded Python helper requires the full venv plus a running Postgres,
neither of which CI has. The script's try/except wrapper around `get_db()`
guarantees the fall-through "PG unreachable" lesson; the integration suite
covers `sibyl.db.SibylDatabase` directly.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
ROUTINES_DIR = REPO_ROOT / "deploy" / "claude-routines"
ROUTINE_21 = ROUTINES_DIR / "21-settlement-stream-health.sh"
CRONTAB = ROUTINES_DIR / "crontab.txt"


# ── Shell-script integrity ────────────────────────────────────────────────


def test_script_exists_and_executable() -> None:
    assert ROUTINE_21.exists(), f"missing {ROUTINE_21}"
    assert ROUTINE_21.stat().st_mode & 0o111, f"{ROUTINE_21} must be chmod +x"


def test_script_parses() -> None:
    """`bash -n` must succeed (no syntax errors)."""
    bash = shutil.which("bash")
    assert bash, "bash not on PATH"
    result = subprocess.run(
        [bash, "-n", str(ROUTINE_21)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, (
        f"{ROUTINE_21.name} failed bash -n:\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )


def test_script_uses_pipefail() -> None:
    """Routines must `set -euo pipefail` for predictable error propagation."""
    text = ROUTINE_21.read_text()
    assert "set -euo pipefail" in text, "must `set -euo pipefail`"


def test_script_sources_lib_lessons() -> None:
    text = ROUTINE_21.read_text()
    assert "_lib_lessons.sh" in text, "must source _lib_lessons.sh"


def test_script_emits_routine_outcome_lesson() -> None:
    text = ROUTINE_21.read_text()
    assert "emit_lesson_routine_outcome" in text, (
        "must emit a routine_outcome lesson via the helper"
    )


def test_script_handles_pg_unreachable() -> None:
    """The whole point of the routine is to be observable even when the DB
    is down. Verify the helper has a guarded try/except around get_db."""
    text = ROUTINE_21.read_text()
    assert "PG unreachable" in text, (
        "must explicitly handle the PG-down case so it still emits an audit row"
    )


def test_script_uses_settlement_channel() -> None:
    """Stream-health routine must filter on channel='settlement'."""
    text = ROUTINE_21.read_text()
    assert "channel = 'settlement'" in text or "channel='settlement'" in text, (
        "must scope query to the settlement channel"
    )


def test_script_distinguishes_stalled_from_fresh() -> None:
    """A 'stalled' domain (was-active, now-silent) must be flagged
    differently from a 'fresh' domain (never produced events).
    The threshold lives in STALL_BACKLOG_THRESHOLD."""
    text = ROUTINE_21.read_text()
    assert "STALL_BACKLOG_THRESHOLD" in text, (
        "stalled-vs-fresh logic must use a named threshold for auditability"
    )


def test_script_idempotent_per_hour() -> None:
    """Re-running the routine within the same hour must short-circuit
    (DONE marker pattern from routines 18+19)."""
    text = ROUTINE_21.read_text()
    assert "DATE_HOUR" in text, "must compute hourly idempotency key"
    assert 'grep -q "^DONE "' in text, "must skip if DONE marker exists for this hour"


# ── Crontab wiring ────────────────────────────────────────────────────────


def test_crontab_wires_routine_21() -> None:
    """Daily 11:00 UTC."""
    text = CRONTAB.read_text()
    assert re.search(
        r"^0\s+11\s+\*\s+\*\s+\*\s+.*21-settlement-stream-health\.sh",
        text,
        re.M,
    ), "crontab.txt must run 21-settlement-stream-health.sh at 11:00 UTC daily"


def test_crontab_routine_21_loads_env() -> None:
    """All routines must source /etc/sibyl/env first (DB creds, ALPACA_*)."""
    text = CRONTAB.read_text()
    line_match = re.search(
        r"^[^\n]*21-settlement-stream-health\.sh[^\n]*$",
        text,
        re.M,
    )
    assert line_match, "could not locate routine-21 crontab line"
    line = line_match.group(0)
    assert "/etc/sibyl/env" in line, (
        "routine-21 cron line must source /etc/sibyl/env for DB creds"
    )
