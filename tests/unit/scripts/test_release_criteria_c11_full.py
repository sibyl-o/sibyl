"""C11 --full: the local integration run installs the extras CI's integration job does.

The same false red as C10. ``check_c11 --full`` ran ``uv run pytest …`` and read any
failure as "local integration suite failed". In a venv that a plain ``uv run`` created
(no extras: no pytest), uv cannot spawn pytest, so a suite that never ran read as a
failed one. The run now asks uv for the extras ``.github/workflows/integration.yml``
installs for the same suite, read from that file here, so the two cannot drift apart.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"


def _ci_integration_extras() -> str:
    wf = (_REPO / ".github" / "workflows" / "integration.yml").read_text()
    lines = re.findall(r"^\s*extras:\s*(.+?)\s*$", wf, flags=re.MULTILINE)
    assert len(lines) == 1, lines
    return lines[0]


def test_full_runs_pytest_with_the_ci_integration_extras(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{tmp_path}/argv.log"\nexit 0\n')
    uv.chmod(0o755)
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
    proc = subprocess.run(
        [
            "bash",
            "-c",
            'source "$0" --v11 --full --remote fakehost\ncheck_c11\n'
            'printf "ROW\\t%s\\n" "${STATUSES[0]}"\n',
            str(_SCRIPT),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(_REPO),
        timeout=60,
    )
    assert "ROW\tPASS" in proc.stdout, (proc.stdout, proc.stderr)
    argv = (tmp_path / "argv.log").read_text().splitlines()
    assert argv == [f"run {_ci_integration_extras()} pytest tests/integration/ -m integration -q"]
