#!/usr/bin/env python3
"""Paper trading health check — cron/timer or manual execution.

Checks:
1. Expected paper traders are running (PID file + process alive, or a systemd
   user unit's MainPID)
2. No stale checkpoints (state files updated recently)
3. Kill switches not tripped
4. Upcoming settlement events (contract expiry dates)

Exit codes:
    0 = all healthy
    1 = warnings (stale checkpoints, missing traders)
    2 = critical (kill switch tripped, all traders dead)

Usage:
    uv run python scripts/paper_health_check.py
    uv run python scripts/paper_health_check.py --json    # Machine-readable output
    uv run python scripts/paper_health_check.py --quiet   # Only print problems
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"

# Expected paper traders: (name, domain_key, state_path, stale_threshold_s, user_unit).
# state_path is relative to PROJECT_ROOT. user_unit names the systemd USER unit whose
# MainPID is the liveness read; None falls back to the data/paper_<domain>_pid file.
# Retired 2026-10-21 (measured on gmk): "Crypto v11" (unit sibyl-paper-crypto-v11 not
# found, no paper_state_v11.json) and "Edge Harvester" (no unit, paper_harvester_state.json
# last written 2026-06-04). DX is the user unit sibyl-dx-paper (main.exe paper-alpaca
# -config configs/paper_alpaca_delta_hedge.toml, WorkingDirectory the repo root), which
# writes data/dx_paper_alpaca_checkpoint.json and no PID file.
EXPECTED_TRADERS: list[tuple[str, str, str, int, str | None]] = [
    ("Economics", "economics", "data/paper_economics_state.json", 600, None),
    ("VRP", "vrp", "data/paper_vrp_state.json", 600, None),
    ("DX (paper-alpaca)", "dx", "data/dx_paper_alpaca_checkpoint.json", 600, "sibyl-dx-paper"),
]

# Map domain_key → PID file (traders without a user_unit)
PID_FILES = {
    "economics": "paper_economics_pid",
    "vrp": "paper_vrp_pid",
}


def check_process_alive(domain: str) -> tuple[bool, int | None]:
    """Check if a paper trader is alive via PID file."""
    pid_file = DATA_DIR / PID_FILES.get(domain, f"paper_{domain}_pid")
    if not pid_file.is_file():
        return False, None
    try:
        pid = int(pid_file.read_text().strip())
        alive = Path(f"/proc/{pid}").is_dir()
        return alive, pid
    except (ValueError, OSError):
        return False, None


def check_unit_alive(unit: str) -> tuple[bool, int | None]:
    """Check a systemd user unit via its MainPID (0 means no running process)."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value", unit],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        pid = int(result.stdout.strip() or 0)
    except (
        subprocess.CalledProcessError,
        FileNotFoundError,
        subprocess.TimeoutExpired,
        ValueError,
    ):
        return False, None
    if pid <= 0:
        return False, None
    return True, pid


def check_state_file(state_path: str, stale_threshold_s: int) -> dict[str, Any]:
    """Check a state file (path relative to PROJECT_ROOT) for staleness, kill switch,
    and settlement dates."""
    path = PROJECT_ROOT / state_path

    result: dict[str, Any] = {
        "file": state_path,
        "exists": False,
        "stale": True,
        "age_s": None,
        "kill_switch": False,
        "trade_count": 0,
        "position_count": 0,
        "pnl_cents": 0,
        "upcoming_settlements": [],
    }

    if not path.is_file():
        return result

    result["exists"] = True

    try:
        age_s = time.time() - path.stat().st_mtime
        result["age_s"] = round(age_s, 1)
        result["stale"] = age_s > stale_threshold_s
    except OSError:
        return result

    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return result

    # Kill switch
    ks = data.get("kill_switch", {})
    if isinstance(ks, dict):
        result["kill_switch"] = bool(ks.get("triggered") or ks.get("active") or ks.get("killed"))
    elif isinstance(ks, bool):
        result["kill_switch"] = ks

    # Trade/position counts
    result["trade_count"] = data.get("trade_count", len(data.get("trade_log", [])))
    positions = data.get("positions", {})
    if isinstance(positions, dict):
        result["position_count"] = len(positions)
    elif isinstance(positions, list):
        result["position_count"] = len(positions)

    # P&L
    result["pnl_cents"] = data.get("realized_pnl_cents", 0) + data.get("unrealized_pnl_cents", 0)

    # Settlement dates from positions
    now = datetime.now(UTC)
    for pos in positions.values() if isinstance(positions, dict) else positions:
        if not isinstance(pos, dict):
            continue
        settlement = pos.get("settlement_date") or pos.get("expiry") or pos.get("expires_at")
        if settlement:
            try:
                dt = datetime.fromisoformat(settlement)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                days_until = (dt - now).total_seconds() / 86400
                if days_until > -1:  # Include recently expired
                    result["upcoming_settlements"].append(
                        {
                            "contract": pos.get("ticker", pos.get("contract_id", "?")),
                            "settlement_date": settlement,
                            "days_until": round(days_until, 1),
                        }
                    )
            except (ValueError, TypeError):
                pass

    # Sort by nearest settlement
    result["upcoming_settlements"].sort(key=lambda x: x["days_until"])

    return result


def run_health_check(*, json_output: bool = False, quiet: bool = False) -> int:
    """Run full health check. Returns exit code."""
    warnings = []
    criticals = []
    info_lines = []

    all_settlements: list[dict[str, Any]] = []

    for name, domain, state_path, stale_s, unit in EXPECTED_TRADERS:
        alive, pid = check_unit_alive(unit) if unit else check_process_alive(domain)
        state = check_state_file(state_path, stale_s)

        # Process status
        if alive:
            info_lines.append(f"  [OK]  {name} (PID {pid}) — running")
        elif state["exists"] and not state["stale"]:
            info_lines.append(
                f"  [OK]  {name} — no PID file but state is fresh ({state['age_s']:.0f}s)"
            )
        elif state["exists"]:
            age_str = _format_age(state["age_s"])
            warnings.append(f"  [WARN] {name} — not running, state stale ({age_str})")
        else:
            warnings.append(f"  [WARN] {name} — not running, no state file")

        # Kill switch
        if state["kill_switch"]:
            criticals.append(f"  [CRIT] {name} — KILL SWITCH TRIPPED")

        # Collect settlements
        for s in state["upcoming_settlements"]:
            s["trader"] = name
            all_settlements.append(s)

        # State summary
        if state["exists"]:
            pnl = state["pnl_cents"]
            pnl_str = f"${pnl / 100:+.2f}" if pnl != 0 else "$0.00"
            tc = state["trade_count"]
            pc = state["position_count"]
            info_lines.append(
                f"         trades={tc}"
                f"  positions={pc}  pnl={pnl_str}"
            )

    # Sort all settlements
    all_settlements.sort(key=lambda x: x["days_until"])

    if json_output:
        output = {
            "timestamp": datetime.now(UTC).isoformat(),
            "warnings": warnings,
            "criticals": criticals,
            "settlements": all_settlements,
            "exit_code": 2 if criticals else (1 if warnings else 0),
        }
        print(json.dumps(output, indent=2))
        return output["exit_code"]

    # Text output
    if not quiet:
        ts = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        print(
            f"=== Sibyl Paper Trading Health Check"
            f" — {ts} ==="
        )
        print()
        print("Process Status:")
        for line in info_lines:
            print(line)

    if criticals:
        print()
        print("CRITICAL:")
        for line in criticals:
            print(line)

    if warnings:
        if not quiet:
            print()
            print("Warnings:")
        for line in warnings:
            print(line)

    if all_settlements and not quiet:
        print()
        print("Upcoming Settlements:")
        for s in all_settlements[:10]:
            days = s["days_until"]
            if days < 0:
                urgency = "OVERDUE"
            elif days < 1:
                urgency = "TODAY"
            elif days < 3:
                urgency = f"{days:.0f}d"
            else:
                urgency = f"{days:.0f}d"
            print(f"  {urgency:>7}  {s['trader']}: {s['contract']}")

    if not warnings and not criticals:
        if not quiet:
            print()
            print("All systems healthy.")
        return 0
    elif criticals:
        return 2
    else:
        return 1


def _format_age(age_s: float | None) -> str:
    if age_s is None:
        return "unknown"
    if age_s < 60:
        return f"{age_s:.0f}s"
    if age_s < 3600:
        return f"{age_s / 60:.0f}m"
    return f"{age_s / 3600:.1f}h"


if __name__ == "__main__":
    json_mode = "--json" in sys.argv
    quiet_mode = "--quiet" in sys.argv
    exit_code = run_health_check(json_output=json_mode, quiet=quiet_mode)
    sys.exit(exit_code)
