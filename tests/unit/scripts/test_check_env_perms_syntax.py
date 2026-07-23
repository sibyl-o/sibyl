"""Tests for the /etc/sibyl/env well-formedness scan in scripts/check_env_perms.sh (OPS #2350).

Behavioral contract:
 1. A well-formed env file (KEY=VALUE, `export KEY=VALUE`, empty/path/`a=b`
    values, `# comments`, blank lines) reports `malformed_line_count == 0`.
 2. A malformed line — a bare token that lost its `KEY=` prefix, the actual
    2026-07-23 gmk line-93 shape — is flagged with its 1-based line number,
    and the script exits non-zero so sibyl-env-perms.timer pages the operator.
    This is what `source /etc/sibyl/env` tries to *execute* under `set -e`,
    exiting 127 and silently killing every oneshot that sources it
    (sibyl-data-freshness-alert.service et al.).
 3. SECRET SAFETY: the offending token IS a secret. It must NEVER appear in
    data/env_perms.json (which the unit's ExecStopPost pipes verbatim into the
    Telegram alert), nor in stdout/stderr. Only line numbers + a categorical
    reason are emitted.
 4. An absent/unreadable env file must not crash the scan (the perms block
    already flags a missing required file) — it just contributes 0 malformed.

The scan target is overridable via SIBYL_ENV_FILE and the output dir via
SIBYL_DATA_DIR, so the script runs fully hermetically against a temp file.

Note on exit codes: the perms block still probes the host's /etc/sibyl/* paths,
which are absent on CI (→ missing → exit 1) but present on gmk-like boxes
(→ exit 0). So the WELL-FORMED cases assert only on the malformed JSON fields,
never the overall exit code. The MALFORMED case asserts exit != 0, which holds
in both environments because a malformed line forces a non-zero exit.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_env_perms.sh"

# The gmk line-93 SHAPE: a bare 64-hex token (a secret value missing its `KEY=`
# prefix). SYNTHETIC value — never a real credential (2026-07-23 incident: the
# original fixture embedded the live token verbatim; secret-scan caught it, key
# rotated). The assertions are shape-based, so a fake token exercises them fully.
_SECRET_TOKEN = "deadbeef" * 8  # 64 hex chars, obviously fake, low-entropy for gitleaks


def _run(env_file: Path, tmp_path: Path) -> tuple[subprocess.CompletedProcess, dict]:
    """Run check_env_perms.sh against `env_file`, return (proc, parsed env_perms.json)."""
    data_dir = tmp_path / "data"
    proc = subprocess.run(
        ["bash", str(_SCRIPT)],
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "SIBYL_ENV_FILE": str(env_file),
            "SIBYL_DATA_DIR": str(data_dir),
        },
        capture_output=True,
        text=True,
    )
    snap = json.loads((data_dir / "env_perms.json").read_text())
    return proc, snap


class TestEnvPermsWellFormedness:
    def test_wellformed_env_reports_zero_malformed(self, tmp_path: Path):
        """Every canonical line shape loads cleanly => 0 malformed."""
        env_file = tmp_path / "good_env"
        env_file.write_text(
            "# Sibyl secrets — edit before starting\n"
            "DB_HOST=localhost\n"
            "DB_PORT=5432\n"
            "ODDS_API_KEY=\n"  # empty value is valid
            "KALSHI_PRIVATE_KEY=/etc/sibyl/kalshi.pem\n"  # path value
            "export FOO=bar\n"  # export prefix is valid for bash source
            "TOKENISH=a=b=c\n"  # `=` in the value is valid
            "\n"  # blank line
            "  # indented comment\n"
        )
        _proc, snap = _run(env_file, tmp_path)
        assert snap["malformed_line_count"] == 0, snap
        assert snap["malformed_lines"] == []

    def test_bare_token_is_flagged_with_line_number_and_nonzero_exit(self, tmp_path: Path):
        """A bare secret token (the incident shape) is flagged; script exits non-zero."""
        env_file = tmp_path / "bad_env"
        env_file.write_text(
            "DB_HOST=localhost\n"
            "SIBYL_DASHBOARD_TOKEN=test-token\n"
            f"{_SECRET_TOKEN}\n"  # line 3: bare token, no KEY=
            "KALSHI_KEY_ID=abc\n"
        )
        proc, snap = _run(env_file, tmp_path)
        assert snap["malformed_line_count"] == 1, snap
        assert snap["malformed_lines"][0]["line"] == 3
        # A malformed line must force a non-zero exit (pages the operator).
        assert proc.returncode != 0

    def test_multiple_malformed_lines_all_reported(self, tmp_path: Path):
        env_file = tmp_path / "bad_env"
        env_file.write_text(
            "DB_HOST=localhost\n"
            f"{_SECRET_TOKEN}\n"  # line 2: bare token
            "KEY WITHOUT EQUALS\n"  # line 4 (after the valid line): not an assignment
            "OK=1\n"
        )
        _proc, snap = _run(env_file, tmp_path)
        lines = sorted(e["line"] for e in snap["malformed_lines"])
        assert snap["malformed_line_count"] == 2, snap
        assert lines == [2, 3]

    def test_secret_token_never_leaks(self, tmp_path: Path):
        """The offending token must not appear in the JSON (piped to Telegram) or output."""
        env_file = tmp_path / "bad_env"
        env_file.write_text(f"GOOD=1\n{_SECRET_TOKEN}\n")
        proc, _snap = _run(env_file, tmp_path)
        raw_json = (tmp_path / "data" / "env_perms.json").read_text()
        assert _SECRET_TOKEN not in raw_json, "secret token leaked into env_perms.json (→ Telegram)"
        assert _SECRET_TOKEN not in proc.stdout
        assert _SECRET_TOKEN not in proc.stderr

    def test_absent_env_file_does_not_crash_scan(self, tmp_path: Path):
        """A missing scan target contributes 0 malformed and does not crash the script."""
        _proc, snap = _run(tmp_path / "does_not_exist", tmp_path)
        assert snap["malformed_line_count"] == 0
        assert snap["malformed_lines"] == []
