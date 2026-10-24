"""The METAR receipt logger's unit: a restarting, memory-capped, credential-free user service.

Parse-only; it never starts the unit.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SERVICE = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-v4-metar-receipt.service"


def _values(section: str, key: str) -> list[str]:
    out, current = [], None
    for raw in SERVICE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
        elif "=" in line and current == section:
            k, v = line.split("=", 1)
            if k.strip() == key:
                out.append(v.strip())
    return out


def test_it_runs_the_logger_script_and_the_script_exists() -> None:
    (exec_start,) = _values("Service", "ExecStart")
    assert exec_start == (
        "/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/weather_v4_metar_receipt.py"
    )
    assert (REPO_ROOT / "scripts" / "weather_v4_metar_receipt.py").is_file()


def test_it_restarts_on_failure_and_is_memory_capped() -> None:
    assert _values("Service", "Restart") == ["on-failure"]
    assert _values("Service", "MemoryMax") == ["256M"]
    assert _values("Service", "Type") == ["simple"]


def test_it_reads_no_credentials() -> None:
    assert _values("Service", "EnvironmentFile") == []
    assert _values("Service", "Environment") == []


def test_it_starts_with_the_user_session() -> None:
    assert _values("Install", "WantedBy") == ["default.target"]
