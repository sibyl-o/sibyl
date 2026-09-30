"""Behavioural exit-code contract for the migrated inverse-convention producers.

The four units migrated on 2026-08-26 previously carried ``SuccessExitStatus=0 1``.
Because 1 was blessed, these exit paths were NEVER OBSERVABLE: a crash and a
finding both rendered ``Result=success``, so nothing could tell them apart and no
test could have caught a regression. Now that 42 is the only blessed non-zero,
the codes carry meaning and have to be pinned behaviourally, not just by grepping
the unit files.

The house rule under test:

    0   ran clean, nothing found
    42  ran to completion AND detected something
    1   the script itself broke
    2   getopt usage error (operator typo), also unblessed
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_PROBE = _REPO / "scripts" / "network_postboot_probe.sh"


def _run_probe(tmp_path: Path, *, tailscale: str, wait_s: str = "1") -> subprocess.CompletedProcess:
    """Run the boot probe with a stubbed `tailscale` first on PATH."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    ts = stub_dir / "tailscale"
    ts.write_text(tailscale)
    ts.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stub_dir}:{os.environ['PATH']}",
        "SIBYL_NETPROBE_TS_WAIT_S": wait_s,
        # SIBYL_DATA_DIR, not an invented name — the probe writes
        # "$SIBYL_DATA_DIR/network_postboot.json". Getting this wrong made the
        # first version of this test write into the repo's real data/ dir.
        "SIBYL_DATA_DIR": str(tmp_path / "data"),
    }
    return subprocess.run(
        ["bash", str(_PROBE)], capture_output=True, text=True, env=env, timeout=120
    )


class TestBootProbeSeparatesBrokenFromOffline:
    """A broken `tailscale status` must NOT render as a detection.

    Panel review of PR #1986 (5 of 7 legs, independently): the caller did
    `if _ts_out=$(ts_online); then`, so rc 2 (the QUERY failed — missing binary,
    unparseable JSON) was indistinguishable from rc 1 (genuinely offline). Both
    fell through to `overall=FAIL` -> `exit 42`, which the unit blesses. A broken
    instrument reported a successful finding — the exact defect this migration
    exists to remove, relocated onto the boot path.
    """

    def test_query_failure_exits_1_not_42(self, tmp_path: Path) -> None:
        # `tailscale status --json` itself fails => ts_online returns 2.
        rc = _run_probe(tmp_path, tailscale="#!/bin/sh\necho 'boom' >&2\nexit 1\n").returncode
        assert rc == 1, (
            f"a broken tailscale query exited {rc}; 42 would be a BLESSED detection "
            "and 0 would be a clean run — both hide the instrument being broken"
        )

    def test_genuinely_offline_exits_42(self, tmp_path: Path) -> None:
        # Valid JSON, Online=false => ts_online returns 1 => a real finding.
        offline = '#!/bin/sh\necho \'{"Self":{"Online":false,"TailscaleIPs":["100.1.1.1"]}}\'\n'
        rc = _run_probe(tmp_path, tailscale=offline).returncode
        assert rc == 42, f"a genuine offline finding exited {rc}, expected 42"


class TestPositionsReconcileSplitsErrorsFromBreaches:
    """A reconciler that ERRORED did not "run to completion", so it is not 42."""

    @pytest.mark.parametrize(
        ("summary", "drift", "expected", "why"),
        [
            ({"total_errors": 0}, {"n_breaches": 0}, 0, "clean run"),
            ({"total_errors": 0}, {"n_breaches": 2}, 42, "drift breaches are a FINDING"),
            (
                {"total_errors": 1},
                {"n_breaches": 0},
                1,
                "a reconciler error is BROKE, not a finding",
            ),
            ({"total_errors": 1}, {"n_breaches": 2}, 1, "an error wins: the run did not complete"),
        ],
    )
    def test_exit_code_split(
        self, monkeypatch, summary: dict, drift: dict, expected: int, why: str
    ) -> None:
        sys.path.insert(0, str(_REPO / "scripts"))
        import positions_reconcile  # noqa: PLC0415

        # Call the PRODUCTION decision, never a reimplementation of it. The
        # first version of this test computed the answer inline and passed
        # against a mutated production path — it tested its own arithmetic.
        escalated = bool(drift.get("n_breaches") or summary.get("total_errors"))
        rc = positions_reconcile.exit_code_for(summary, drift, escalated=escalated)
        assert rc == expected, f"{why}: got {rc}"


def test_entrypoints_actually_propagate_the_exit_code() -> None:
    """`main()` must be wrapped in sys.exit / SystemExit.

    Panel finding: a bare `main()` call makes `return 42` a no-op — the process
    exits 0 and a real detection renders CLEAN. This was unobservable while 1 was
    blessed, because 0 and 1 were both success.
    """
    for rel in (
        "scripts/daily_reconcile.py",
        "scripts/positions_reconcile.py",
        "scripts/price_cache_seam_watch.py",
        "scripts/doctor_probe_alert.py",
    ):
        text = (_REPO / rel).read_text()
        assert "sys.exit(main(" in text or "SystemExit(main(" in text, (
            f"{rel}: main()'s return value never reaches the process exit status, "
            "so a detection would render as a clean run"
        )


class TestBootProbeRefusesAPartialVerdict:
    """A verdict is only meaningful if every check actually ran.

    `overall` defaults to PASS and only flips on an explicit check FAIL, and the
    script runs `set -uo pipefail` WITHOUT `-e` (deliberately — aborting early on
    a boot-path probe has its own risks). That default is the hazard: anything
    that stops a check from reporting leaves PASS standing, and the probe would
    call the network healthy because it never looked.

    Today every check block calls append_result in BOTH branches, so no check can
    silently vanish — this guard is a ratchet against that invariant being broken
    by a future edit, not a fix for a currently-reachable path. The roster is the
    thing that makes it safe by construction rather than by inspection.
    """

    def test_a_check_that_never_reports_exits_1_not_0_or_42(self, tmp_path: Path) -> None:
        src = _PROBE.read_text()
        assert 'EXPECTED_CHECKS="' in src, "the roster guard is gone"
        # Add a roster entry nothing will ever report — the same shape as a
        # future check block losing its append_result.
        broken = re.sub(
            r'^EXPECTED_CHECKS=".*"$',
            'EXPECTED_CHECKS="routable_ipv4 tailscale sshd_listen external_https never_reports"',
            src,
            count=1,
            flags=re.M,
        )
        probe = tmp_path / "probe.sh"
        probe.write_text(broken)
        env = {
            **os.environ,
            "SIBYL_DATA_DIR": str(tmp_path / "data"),
            "SIBYL_NETPROBE_TS_WAIT_S": "1",
        }
        r = subprocess.run(
            ["bash", str(probe)], capture_output=True, text=True, env=env, timeout=120
        )
        assert r.returncode == 1, (
            f"a partial run exited {r.returncode}; 0 would claim the network is "
            "healthy and 42 would claim a finding — from a probe that did not look"
        )
        assert "INCOMPLETE" in r.stderr, "the refusal must name itself in the journal"


class TestBootProbeArtifactNeverLies:
    """The artifact must never claim a verdict the unit refused.

    Panel review of #1988 (6/7 legs, post-merge — I skipped the review before
    merging, which is how this shipped): the completeness guard ran AFTER the
    JSON write and after the verdict echo. So on the one run the guard exists
    for, the probe wrote `"overall": "PASS"` to disk, logged PASS, and only then
    said INCOMPLETE and exited 1. The unit failed correctly while the artifact
    lied — and post_boot_sanity.sh reads the artifact, not the unit.

    That is the same "couldn't-tell reads as fine" shape the whole exit-contract
    workstream removes, reintroduced at the consumer boundary.
    """

    @staticmethod
    def _artifact(tmp_path: Path) -> dict:
        return json.loads((tmp_path / "data" / "network_postboot.json").read_text())

    def test_incomplete_run_stamps_the_artifact_not_a_verdict(self, tmp_path: Path) -> None:
        src = _PROBE.read_text()
        broken = re.sub(
            r'^EXPECTED_CHECKS=".*"$',
            'EXPECTED_CHECKS="routable_ipv4 tailscale sshd_listen external_https never_reports"',
            src,
            count=1,
            flags=re.M,
        )
        probe = tmp_path / "probe.sh"
        probe.write_text(broken)
        env = {
            **os.environ,
            "SIBYL_DATA_DIR": str(tmp_path / "data"),
            "SIBYL_NETPROBE_TS_WAIT_S": "1",
        }
        r = subprocess.run(
            ["bash", str(probe)], capture_output=True, text=True, env=env, timeout=180
        )

        assert r.returncode == 1, f"incomplete run exited {r.returncode}"
        art = self._artifact(tmp_path)
        assert art["overall"] == "INCOMPLETE", (
            f"artifact says {art['overall']!r} on a run the unit refused — a consumer "
            "reading this file would conclude the network is healthy"
        )
        assert "never_reports" in art["incomplete_reason"], "the reason must name the gap"
        assert "PASS" not in r.stderr.split("INCOMPLETE")[0], (
            "the log announced a verdict before retracting it"
        )

    def test_broken_instrument_uses_the_same_path_and_leaves_an_artifact(
        self, tmp_path: Path
    ) -> None:
        """A stale artifact from an earlier boot must not read as current.

        The tailscale rc>=2 path used to exit BEFORE the write, leaving no file
        at all, while the roster path left a misleading one. Consumers could not
        write one correct rule against that.
        """
        r = _run_probe(tmp_path, tailscale="#!/bin/sh\necho boom >&2\nexit 1\n")
        assert r.returncode == 1
        art = self._artifact(tmp_path)
        assert art["overall"] == "INCOMPLETE"
        assert "tailscale_query_rc" in art["incomplete_reason"]

    def test_an_emptied_roster_refuses_to_run(self, tmp_path: Path) -> None:
        """A ratchet that can be disabled by blanking its own list is not a ratchet."""
        src = re.sub(
            r'^EXPECTED_CHECKS=".*"$', 'EXPECTED_CHECKS=""', _PROBE.read_text(), count=1, flags=re.M
        )
        probe = tmp_path / "probe.sh"
        probe.write_text(src)
        env = {**os.environ, "SIBYL_DATA_DIR": str(tmp_path / "data")}
        r = subprocess.run(
            ["bash", str(probe)], capture_output=True, text=True, env=env, timeout=120
        )
        assert r.returncode == 1, "an empty roster silently disabled the guard"
        assert "inert" in r.stderr
