"""Tests for scripts/clear_shutdown_halt.sh (sibyl-dx-paper ExecStartPre).

Behavioral contract:
 1. Missing halt.json exits 0 (never blocks startup).
 2. Shutdown-origin halt ("reason":"shutdown:…") is cleared.
 3. Non-shutdown halt (kill-switch, data-quality) is preserved — operator
    must still acknowledge.
 4. Malformed JSON exits 0 without clearing (fail-safe, preserves state).

Guards the regression from 2026-04-19 where a shutdown-origin halt
persisted across restart and silently blocked every dx-paper cycle
for hours.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "clear_shutdown_halt.sh"


def _run(halt_dir: Path) -> subprocess.CompletedProcess:
    """Run the script with HALT_FILE pointed at halt_dir/halt.json."""
    return subprocess.run(
        ["/bin/bash", "-c", f'HALT_FILE="{halt_dir}/halt.json"; exec {_SCRIPT}'],
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.fixture
def halt_dir(tmp_path: Path, monkeypatch) -> Path:
    """Redirect the script's hardcoded /tmp/sibyl-dx to a tmp dir.

    The script's HALT_FILE path is a constant; we override via bash -c with
    an exported env var AND a sed-replaced HALT_FILE at invocation time.
    """
    d = tmp_path / "sibyl-dx"
    d.mkdir()
    return d


def _run_with_file(halt_file: Path) -> subprocess.CompletedProcess:
    """Run the script with HALT_FILE overridden via a sed-injected constant.

    The shell script hardcodes /tmp/sibyl-dx/halt.json. We wrap it with a
    per-test bash that defines HALT_FILE before sourcing a version with
    the `HALT_FILE=` line stripped so our outer definition wins.
    """
    script_body = _SCRIPT.read_text()
    # Strip the hardcoded HALT_FILE= line; our wrapper defines it first.
    modified = "\n".join(
        line for line in script_body.splitlines() if not line.lstrip().startswith("HALT_FILE=")
    )
    wrapper = f'HALT_FILE="{halt_file}"\n' + modified
    return subprocess.run(
        ["/bin/bash", "-c", wrapper],
        capture_output=True,
        text=True,
        timeout=10,
    )


class TestClearShutdownHalt:
    def test_missing_file_exits_zero(self, tmp_path: Path):
        result = _run_with_file(tmp_path / "nonexistent.json")
        assert result.returncode == 0

    def test_shutdown_halt_cleared(self, tmp_path: Path):
        halt = tmp_path / "halt.json"
        halt.write_text(
            json.dumps(
                {
                    "halted": True,
                    "reason": "shutdown:sigterm",
                    "source": "dx",
                    "halted_at": "2026-04-19T12:00:00.000000Z",
                }
            )
        )
        result = _run_with_file(halt)
        assert result.returncode == 0
        cleared = json.loads(halt.read_text())
        assert cleared["halted"] is False
        assert cleared["reason"] == ""
        assert "cleared shutdown-origin halt" in result.stderr

    def test_killswitch_halt_preserved(self, tmp_path: Path):
        """Non-shutdown halts must NOT be cleared — operator ack required."""
        halt = tmp_path / "halt.json"
        original = {
            "halted": True,
            "reason": "killswitch:drawdown_10pct",
            "source": "dx",
            "halted_at": "2026-04-19T12:00:00.000000Z",
        }
        halt.write_text(json.dumps(original))
        result = _run_with_file(halt)
        assert result.returncode == 0
        preserved = json.loads(halt.read_text())
        assert preserved == original, "kill-switch halt must persist"

    def test_data_quality_halt_preserved(self, tmp_path: Path):
        halt = tmp_path / "halt.json"
        original = {
            "halted": True,
            "reason": "data_quality:stale_feed",
            "source": "dx",
            "halted_at": "2026-04-19T12:00:00.000000Z",
        }
        halt.write_text(json.dumps(original))
        result = _run_with_file(halt)
        assert result.returncode == 0
        preserved = json.loads(halt.read_text())
        assert preserved == original

    def test_malformed_json_exits_zero(self, tmp_path: Path):
        """Malformed halt file must not block startup — exit 0 regardless."""
        halt = tmp_path / "halt.json"
        halt.write_text("{not json")
        result = _run_with_file(halt)
        # grep -q on a non-shutdown-matching file just returns non-zero
        # but `set +e` at top of script prevents propagation.
        assert result.returncode == 0
