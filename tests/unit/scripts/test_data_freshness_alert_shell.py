"""Tests for scripts/data_freshness_alert.sh (OPS #1519).

Behavioral contract:
 1. A large "all fresh" poll exits 0. The `STALE_SOURCES` extraction
    block (which runs on *every* poll, before the stale check) must not
    crash the unit. The original `printf … | python3 <<'EOF'` construct
    fed python a program (heredoc) AND data (pipe) on the same stdin, so
    once the JSON payload outgrew the 64 KB pipe buffer `printf` took a
    SIGPIPE/EPIPE ("write error: Broken pipe") and, under
    `set -o pipefail`, failed the whole service intermittently — the
    `sibyl-data-freshness-alert.service` "Exited with status 1" trips.
 2. The same bug left `STALE_SOURCES` *always empty* (python read its
    program from the heredoc, so `sys.stdin.read()` returned ""), so
    fired alerts never listed which sources were stale. The fix
    (`python3 -c` with stdin = the pipe) must put the stale source
    names back in the alert body.
 3. Transient (single-cycle) staleness and an unreachable dashboard
    both exit 0 — this is a best-effort alert oneshot and must never
    flap to `failed` on expected conditions.

The script is exercised hermetically: a stub `curl` on PATH serves a
controlled `/api/data-freshness` payload, STATE_DIR is a tmp dir, and
the telegram delivery lib is replaced via SIBYL_REPO so no real
telegram/openclaw/network call is made.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "data_freshness_alert.sh"


def _write_stub_curl(bindir: Path) -> None:
    """A fake `curl` that just prints $FAKE_CURL_PAYLOAD (the dashboard body)."""
    bindir.mkdir(parents=True, exist_ok=True)
    curl = bindir / "curl"
    # `printf %s` (not cat) so an empty payload file => empty stdout, which the
    # script reads as "dashboard unreachable".
    curl.write_text('#!/usr/bin/env bash\nprintf %s "$(cat "${FAKE_CURL_PAYLOAD}" 2>/dev/null)"\n')
    curl.chmod(0o755)


def _write_fake_telegram_repo(repo: Path) -> None:
    """A fake SIBYL_REPO whose telegram lib records (subject, body) instead of sending.

    The capture path comes from $SIBYL_TEST_TG_CAPTURE at call time (passed via
    the run env) so we never embed a path into the generated script.
    """
    lib = repo / "scripts" / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "telegram_notify.sh").write_text(
        r"""#!/usr/bin/env bash
telegram_notify() {
  printf 'SUBJECT=%s\nBODY=%s\n' "$1" "$2" > "$SIBYL_TEST_TG_CAPTURE"
  return 0
}
"""
    )


def _big_payload(*, n: int, stale_idx: set[int] | None = None) -> str:
    """Build a >64 KB freshness payload of n sources (old code EPIPE'd past 64 KB)."""
    stale_idx = stale_idx or set()
    pad = "padded_name_to_inflate_payload_size_" + "x" * 32
    sources = [
        {
            "name": f"SRC_{i:03d}_{pad}",
            "path": f"data/x/source_{i}.parquet",
            "stale": i in stale_idx,
            "age_s": 999999.0 + i if i in stale_idx else 120.0 + i,
            "threshold_s": 3600,
            "warn_threshold_s": 2700,
            "cadence_label": "hourly",
            "responsible_unit": f"sibyl-ingest-{i}.service",
            "last_updated": "2026-06-12T00:00:00+00:00",
            "state": "stale" if i in stale_idx else "fresh",
            "exists": True,
        }
        for i in range(n)
    ]
    return json.dumps(
        {
            "sources": sources,
            "stale_count": len(stale_idx),
            "warn_count": 0,
            "total": n,
        }
    )


def _run(
    payload: str,
    *,
    tmp_path: Path,
    state_dir: Path,
    telegram_token: str = "",
    fake_repo: Path | None = None,
    tg_capture: Path | None = None,
) -> subprocess.CompletedProcess:
    bindir = tmp_path / "fakebin"
    _write_stub_curl(bindir)
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(payload)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin:/usr/local/bin",
        "FAKE_CURL_PAYLOAD": str(payload_file),
        "STATE_DIR": str(state_dir),
        "SIBYL_DASHBOARD_TOKEN": "test-token",
        "SIBYL_REPO": str(fake_repo) if fake_repo else str(_REPO_ROOT),
        # Skip the openclaw fast-path branch entirely (it hardcodes a real
        # binary path); the fake repo's telegram lib handles delivery.
        "SIBYL_TELEGRAM_FAST": "1",
    }
    if telegram_token:
        env["TELEGRAM_BOT_TOKEN"] = telegram_token
    if tg_capture is not None:
        env["SIBYL_TEST_TG_CAPTURE"] = str(tg_capture)
    return subprocess.run(
        ["/bin/bash", str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


class TestDataFreshnessAlertShell:
    def test_script_exists_and_executable(self):
        assert _SCRIPT.exists(), f"missing {_SCRIPT}"
        assert _SCRIPT.stat().st_mode & 0o111, "script must be executable (chmod +x)"

    def test_large_all_fresh_payload_exits_zero(self, tmp_path: Path):
        """OPS #1519: a >64 KB all-fresh poll must exit 0.

        The STALE_SOURCES block runs on every poll before the stale check;
        the old `printf | python3 <<EOF` form took a broken-pipe failure
        here once the payload exceeded the pipe buffer (exit 141/1).
        """
        payload = _big_payload(n=500)  # ~175 KB, well past the 64 KB pipe buffer
        assert len(payload) > 64 * 1024, (
            "payload must exceed the pipe buffer to be a real regression"
        )
        result = _run(payload, tmp_path=tmp_path, state_dir=tmp_path / "state")
        assert result.returncode == 0, (
            f"large all-fresh poll failed (rc={result.returncode}) — the broken-pipe "
            f"regression is back\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        assert "Broken pipe" not in result.stderr, f"EPIPE regression:\n{result.stderr}"
        assert "all 500 sources fresh" in result.stdout

    def test_alert_body_lists_stale_source_names(self, tmp_path: Path):
        """The fired alert body must list the stale source names.

        Guards the latent correctness half of the bug: the old heredoc form
        made python read its program from stdin, so `sys.stdin.read()`
        returned "" and STALE_SOURCES was always empty.
        """
        fake_repo = tmp_path / "fake_repo"
        capture = tmp_path / "telegram_capture.txt"
        _write_fake_telegram_repo(fake_repo)
        state_dir = tmp_path / "state"
        # Source index 2 is stale; needs an identifiable name in the body.
        payload = _big_payload(n=60, stale_idx={2})
        stale_name = json.loads(payload)["sources"]
        stale_name = next(s["name"] for s in stale_name if s["stale"])

        # Cycle 1 primes prev_stale=1 (single-cycle gate suppresses the alert).
        r1 = _run(
            payload,
            tmp_path=tmp_path,
            state_dir=state_dir,
            telegram_token="test-token",
            fake_repo=fake_repo,
            tg_capture=capture,
        )
        assert r1.returncode == 0, f"priming cycle failed:\n{r1.stderr}"
        assert not capture.exists(), "first stale cycle must NOT alert (2-cycle gate)"

        # Cycle 2: prev_stale>0 -> alert fires -> fake telegram_notify records the body.
        r2 = _run(
            payload,
            tmp_path=tmp_path,
            state_dir=state_dir,
            telegram_token="test-token",
            fake_repo=fake_repo,
            tg_capture=capture,
        )
        assert r2.returncode == 0, f"alert cycle failed:\n{r2.stderr}"
        assert capture.exists(), f"second stale cycle should have alerted\nstdout: {r2.stdout}"
        body = capture.read_text()
        assert "Stale sources:" in body
        assert stale_name in body, (
            f"stale source name missing from alert body (STALE_SOURCES empty?):\n{body}"
        )

    def test_stale_first_cycle_is_transient_and_exits_zero(self, tmp_path: Path):
        """A single stale poll is gated (transient) and exits 0 without alerting."""
        payload = _big_payload(n=40, stale_idx={1})
        result = _run(payload, tmp_path=tmp_path, state_dir=tmp_path / "state")
        assert result.returncode == 0, f"stale-first-cycle failed:\n{result.stderr}"
        assert "transient" in result.stdout

    def test_dashboard_unreachable_exits_zero(self, tmp_path: Path):
        """An empty curl body (dashboard down) must skip cleanly, exit 0."""
        result = _run("", tmp_path=tmp_path, state_dir=tmp_path / "state")
        assert result.returncode == 0, f"unreachable path failed:\n{result.stderr}"
        assert "unreachable" in result.stdout
