"""Smoke tests for routines 18 (pnl-truth-daily) + 19 (zombie-trader-sweep).

These are shell-only routines that wrap small Python helpers; the contract
the test verifies is:

  1. Both scripts pass `bash -n` (parse-clean).
  2. Both scripts are executable.
  3. The embedded Python helpers don't crash on:
     - empty data/paper_*_state.json directory
     - paper state files with missing fields
     - paper state files with bogus types
  4. Crontab.txt registers both scripts at the spec'd cadence.

We do NOT exercise the live PG / Telegram / lessons-emit paths — those
require devdb01 or the production gmk env. The integration suite already
covers TradesAttribution.

The test runs the embedded Python in a tmp_path that contains a fake
data/ directory; that's enough to exercise the file-side code path.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ROUTINES_DIR = REPO_ROOT / "deploy" / "claude-routines"
ROUTINE_18 = ROUTINES_DIR / "18-pnl-truth-daily.sh"
ROUTINE_19 = ROUTINES_DIR / "19-zombie-trader-sweep.sh"
CRONTAB = ROUTINES_DIR / "crontab.txt"


# ── Shell-script integrity ────────────────────────────────────────────────


@pytest.mark.parametrize("script", [ROUTINE_18, ROUTINE_19])
def test_script_exists_and_executable(script: Path) -> None:
    assert script.exists(), f"missing {script}"
    assert script.stat().st_mode & 0o111, f"{script} must be chmod +x"


@pytest.mark.parametrize("script", [ROUTINE_18, ROUTINE_19])
def test_script_parses(script: Path) -> None:
    """`bash -n` must succeed (no syntax errors)."""
    bash = shutil.which("bash")
    assert bash, "bash not on PATH"
    result = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, (
        f"{script.name} failed bash -n:\nstdout: {result.stdout}\nstderr: {result.stderr}"
    )


@pytest.mark.parametrize("script", [ROUTINE_18, ROUTINE_19])
def test_script_uses_pipefail(script: Path) -> None:
    """All routines under deploy/claude-routines/ must use `set -euo pipefail`."""
    text = script.read_text()
    assert "set -euo pipefail" in text, f"{script.name} must `set -euo pipefail`"


@pytest.mark.parametrize("script", [ROUTINE_18, ROUTINE_19])
def test_script_sources_lib_lessons(script: Path) -> None:
    text = script.read_text()
    assert "_lib_lessons.sh" in text, f"{script.name} must source _lib_lessons.sh"


# ── Crontab wiring ────────────────────────────────────────────────────────


def test_crontab_wires_routine_18() -> None:
    text = CRONTAB.read_text()
    # Mon-Fri 22:00 UTC
    assert re.search(r"^0\s+22\s+\*\s+\*\s+1-5\s+.*18-pnl-truth-daily\.sh", text, re.M), (
        "crontab.txt must run 18-pnl-truth-daily.sh at 22:00 UTC Mon-Fri"
    )
    # Sat-Sun 12:00 UTC
    assert re.search(r"^0\s+12\s+\*\s+\*\s+6,0\s+.*18-pnl-truth-daily\.sh", text, re.M), (
        "crontab.txt must run 18-pnl-truth-daily.sh at 12:00 UTC Sat-Sun"
    )


def test_crontab_wires_routine_19() -> None:
    text = CRONTAB.read_text()
    assert re.search(r"^30\s+12\s+\*\s+\*\s+\*\s+.*19-zombie-trader-sweep\.sh", text, re.M), (
        "crontab.txt must run 19-zombie-trader-sweep.sh at 12:30 UTC daily"
    )


# ── Python-helper smoke tests (extracted inline blocks) ───────────────────


def _python_block(text: str, marker: str) -> str:
    """Pull a heredoc-bounded Python block out of the script for direct exec.

    Both routines embed inline Python via `python - <<'PY' ... PY` (strict
    quoting, no shell expansion). We grab the block following the marker
    so we can run it standalone with a stubbed cwd.
    """
    # The script's heredoc looks like:
    #   PAPER_TSV=$(... python - <<'PY' 2>>"$RUN_LOG"\n<code>\nPY\n) ...
    # so we need `.*?` after `'PY'` (to swallow the optional redirect) up
    # to the first newline, then capture body up to the next `\nPY` line.
    pattern = rf"{re.escape(marker)}.*?<<'PY'[^\n]*\n(.*?)\nPY\b"
    m = re.search(pattern, text, re.S)
    assert m, f"could not extract Python block after marker {marker!r}"
    return m.group(1)


def _run_python(
    code: str, cwd: Path, *, argv_extra: list[str] | None = None
) -> subprocess.CompletedProcess:
    """Run a Python snippet in `cwd` with no Sibyl imports needed."""
    args = ["python3", "-c", code]
    if argv_extra:
        args.extend(argv_extra)
    return subprocess.run(args, capture_output=True, text=True, cwd=str(cwd), timeout=15)


def test_routine_18_paper_scan_handles_missing_dir(tmp_path: Path) -> None:
    """File-scan helper: empty data/ → emits no rows, exits 0."""
    text = ROUTINE_18.read_text()
    code = _python_block(text, "PAPER_TSV=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    result = _run_python(code, tmp_path)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    # Empty data → no output lines.
    assert result.stdout.strip() == "", f"unexpected output: {result.stdout!r}"


def test_routine_18_paper_scan_handles_malformed_state(tmp_path: Path) -> None:
    """Bogus state file → does not crash, emits read_failed comment for that domain."""
    text = ROUTINE_18.read_text()
    code = _python_block(text, "PAPER_TSV=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "paper_broken_state.json").write_text("{not valid json")
    result = _run_python(code, tmp_path)
    assert result.returncode == 0
    assert "broken" in result.stdout
    assert "read_failed" in result.stdout


def test_routine_18_paper_scan_minimal_state(tmp_path: Path) -> None:
    """Well-formed state → TSV row with realized/unrealized/positions."""
    text = ROUTINE_18.read_text()
    code = _python_block(text, "PAPER_TSV=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    state = {
        "realized_pnl_cents": -1234,
        "unrealized_pnl_cents": 567,
        "positions": {"AAPL": {}, "TSLA": {}},
        "trade_count": 5,
        "winning_trades": 3,
    }
    (tmp_path / "data" / "paper_equities_state.json").write_text(json.dumps(state))
    result = _run_python(code, tmp_path)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    line = result.stdout.strip()
    parts = line.split("\t")
    assert parts[0] == "equities"
    assert parts[1] == "-1234"
    assert parts[2] == "567"
    assert parts[3] == "2"
    assert parts[4] == "5"
    assert abs(float(parts[5]) - 0.6) < 1e-9


def test_routine_18_file_anomaly_helper_handles_missing_dir(tmp_path: Path) -> None:
    """Position-level anomaly scan: no data/ → returns empty list."""
    text = ROUTINE_18.read_text()
    code = _python_block(text, "FILE_ANOMALIES=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    result = _run_python(code, tmp_path)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert json.loads(result.stdout.strip()) == []


def test_routine_18_file_anomaly_flags_underwater_position(tmp_path: Path) -> None:
    """Position with unrealized_pnl_cents < -10000 → one anomaly row."""
    text = ROUTINE_18.read_text()
    code = _python_block(text, "FILE_ANOMALIES=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    state = {
        "positions": {
            "BIG_LOSER": {"unrealized_pnl_cents": -15000},
            "SMALL": {"unrealized_pnl_cents": -100},
        }
    }
    (tmp_path / "data" / "paper_crypto_state.json").write_text(json.dumps(state))
    result = _run_python(code, tmp_path)
    assert result.returncode == 0
    rows = json.loads(result.stdout.strip())
    assert len(rows) == 1
    assert rows[0]["domain"] == "crypto"
    assert rows[0]["value_cents"] == -15000
    assert rows[0]["position_key"] == "BIG_LOSER"


# ── Routine 19 smoke ──────────────────────────────────────────────────────


def test_routine_19_zombie_scan_handles_missing_dir(tmp_path: Path) -> None:
    text = ROUTINE_19.read_text()
    code = _python_block(text, "ZOMBIES_JSON=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    result = _run_python(code, tmp_path)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert json.loads(result.stdout.strip()) == []


def test_routine_19_zombie_scan_flags_real_zombie(tmp_path: Path) -> None:
    """≥10 open + realized==0 + ≥100 history → zombie row."""
    text = ROUTINE_19.read_text()
    code = _python_block(text, "ZOMBIES_JSON=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    state = {
        "realized_pnl_cents": 0,
        "positions": {f"P{i}": {} for i in range(12)},
        "pnl_history": [{"ts": i} for i in range(120)],
    }
    (tmp_path / "data" / "paper_nhl_state.json").write_text(json.dumps(state))
    result = _run_python(code, tmp_path)
    assert result.returncode == 0
    rows = json.loads(result.stdout.strip())
    assert len(rows) == 1
    assert rows[0]["domain"] == "nhl"
    assert rows[0]["open_positions"] == 12
    assert rows[0]["pnl_history_len"] == 120


def test_routine_19_zombie_scan_skips_healthy_book(tmp_path: Path) -> None:
    """Realized != 0 (something has settled) → not a zombie."""
    text = ROUTINE_19.read_text()
    code = _python_block(text, "ZOMBIES_JSON=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    state = {
        "realized_pnl_cents": -123,  # not zero — money has moved
        "positions": {f"P{i}": {} for i in range(50)},
        "pnl_history": [{"ts": i} for i in range(500)],
    }
    (tmp_path / "data" / "paper_mlb_state.json").write_text(json.dumps(state))
    result = _run_python(code, tmp_path)
    assert result.returncode == 0
    assert json.loads(result.stdout.strip()) == []


def test_routine_19_zombie_scan_skips_low_history(tmp_path: Path) -> None:
    """Open positions but history < 100 → fresh boot, not zombie."""
    text = ROUTINE_19.read_text()
    code = _python_block(text, "ZOMBIES_JSON=$(/home/sibyl/sibyl/.venv/bin/python")
    (tmp_path / "data").mkdir()
    state = {
        "realized_pnl_cents": 0,
        "positions": {f"P{i}": {} for i in range(15)},
        "pnl_history": [{"ts": i} for i in range(50)],  # under threshold
    }
    (tmp_path / "data" / "paper_weather_state.json").write_text(json.dumps(state))
    result = _run_python(code, tmp_path)
    assert result.returncode == 0
    assert json.loads(result.stdout.strip()) == []
