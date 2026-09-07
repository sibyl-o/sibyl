"""The census must work when the fleet does not.

On 2026-09-01 all 8 self-hosted runners were still registered to the
pre-migration repo. `gh api repos/sibyl-o/sibyl/actions/runners` returned
`total_count: 0` and every self-hosted job queued forever — including
`nightly.yml`'s `runner-roll-call`, whose mechanism (occupy all 8 shards, echo
$RUNNER_NAME) requires the very runners it is checking. It did not fail. It
never ran, which produces no alert at all.

These tests pin the three properties that make the census a real out-of-band
control: it runs GitHub-hosted, it refuses rather than guesses when it cannot
learn the expected pool, and it distinguishes "the instrument is broken" from
"the instrument found a problem".
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts/check_runner_census.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_runner_census", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


census_mod = _load()


def _api(names: list[str], *, online: list[str] | None = None) -> list[dict]:
    """The REAL shape of `gh api .../actions/runners`.

    Observed live: {"total_count": N, "runners":[{"id","name","os","status",
    "busy","labels"}]}. `poll_runners` returns the inner list.
    """
    live = names if online is None else online
    return [
        {
            "id": i,
            "name": n,
            "os": "linux",
            "status": "online" if n in live else "offline",
            "busy": False,
            "labels": [{"name": "self-hosted"}, {"name": "Linux"}, {"name": "X64"}],
        }
        for i, n in enumerate(names, start=1)
    ]


class TestExpectedPoolIsSingleSourced:
    def test_it_parses_the_script_that_creates_the_pool(self) -> None:
        count, names = census_mod.expected_pool(str(_REPO / "scripts/setup_gh_runner_pool.sh"))
        assert count == 8
        # Runner 1 is the original install and carries the bare stem.
        assert names[0] == "gmk-nucbox"
        assert names[-1] == "gmk-nucbox-8"
        assert len(names) == count

    def test_it_REFUSES_rather_than_defaulting(self, tmp_path: Path) -> None:
        """A guessed expectation is the defect the census exists to catch.

        If the setup script grows to 12 runners and this keeps asserting a
        hardcoded 8, the census passes green while four runners are missing.
        """
        bad = tmp_path / "setup.sh"
        bad.write_text("#!/bin/bash\necho nothing\n")
        with pytest.raises(census_mod.CensusBroken):
            census_mod.expected_pool(str(bad))

    def test_a_missing_script_is_broken_not_healthy(self, tmp_path: Path) -> None:
        with pytest.raises(census_mod.CensusBroken):
            census_mod.expected_pool(str(tmp_path / "absent.sh"))

    def test_the_expectation_TRACKS_the_script(self, tmp_path: Path) -> None:
        """Change the pool size, and the census expects the new size."""
        src = (_REPO / "scripts/setup_gh_runner_pool.sh").read_text()
        grown = tmp_path / "setup.sh"
        grown.write_text(src.replace('TARGET_COUNT="${1:-8}"', 'TARGET_COUNT="${1:-12}"'))
        count, names = census_mod.expected_pool(str(grown))
        assert count == 12
        assert "gmk-nucbox-12" in names


class TestCensusVerdicts:
    @staticmethod
    def _patch(monkeypatch, runners: list[dict]) -> None:
        monkeypatch.setattr(census_mod, "poll_runners", lambda repo: runners)

    def test_a_full_healthy_pool_passes(self, monkeypatch) -> None:
        names = ["gmk-nucbox"] + [f"gmk-nucbox-{n}" for n in range(2, 9)]
        self._patch(monkeypatch, _api(names))
        code, lines = census_mod.census(
            "o/r", grace_seconds=0, setup_script=str(_REPO / "scripts/setup_gh_runner_pool.sh")
        )
        assert code == census_mod.EXIT_OK
        assert not any("MISSING" in ln for ln in lines)

    def test_the_2026_09_01_signature_is_detected(self, monkeypatch) -> None:
        """Zero registrations — the incident this file exists for."""
        self._patch(monkeypatch, [])
        code, lines = census_mod.census(
            "o/r", grace_seconds=0, setup_script=str(_REPO / "scripts/setup_gh_runner_pool.sh")
        )
        assert code == census_mod.EXIT_DETECTED
        assert any("NO RUNNERS ARE REGISTERED" in ln for ln in lines)

    def test_a_count_alone_would_not_have_been_enough(self, monkeypatch) -> None:
        """Eight runners registered under the WRONG NAMES still fails.

        A pool rebuilt under different names, or a stale duplicate masking a dead
        host, keeps total_count at 8 while the expected machines are gone.
        """
        wrong = [f"ephemeral-{n}" for n in range(1, 9)]
        self._patch(monkeypatch, _api(wrong))
        code, lines = census_mod.census(
            "o/r", grace_seconds=0, setup_script=str(_REPO / "scripts/setup_gh_runner_pool.sh")
        )
        assert code == census_mod.EXIT_DETECTED
        assert any("MISSING" in ln for ln in lines)
        assert any("unexpected registrations" in ln for ln in lines)

    def test_registered_but_offline_is_not_healthy(self, monkeypatch) -> None:
        """Registration is not liveness."""
        names = ["gmk-nucbox"] + [f"gmk-nucbox-{n}" for n in range(2, 9)]
        self._patch(monkeypatch, _api(names, online=names[:3]))
        code, lines = census_mod.census(
            "o/r", grace_seconds=0, setup_script=str(_REPO / "scripts/setup_gh_runner_pool.sh")
        )
        assert code == census_mod.EXIT_DETECTED
        assert any("REGISTERED BUT OFFLINE" in ln for ln in lines)

    def test_a_stray_online_runner_cannot_mask_a_dead_expected_one(self, monkeypatch) -> None:
        """The count-masking hole: 8 online, but the wrong 8.

        `len(online) >= expected_n` passes here — an expected runner is offline
        and an unexpected one is online, so the total still reaches 8. That is
        the pool-rebuild case this file claims to catch, reported green.
        """
        expected = ["gmk-nucbox"] + [f"gmk-nucbox-{n}" for n in range(2, 9)]
        registered = expected + ["ephemeral-1"]
        online = [n for n in expected if n != "gmk-nucbox-8"] + ["ephemeral-1"]
        assert len(online) == 8, "precondition: a COUNT check would see 8 and pass"
        self._patch(monkeypatch, _api(registered, online=online))
        code, lines = census_mod.census(
            "o/r", grace_seconds=0, setup_script=str(_REPO / "scripts/setup_gh_runner_pool.sh")
        )
        assert code == census_mod.EXIT_DETECTED
        assert any("gmk-nucbox-8" in ln and "OFFLINE" in ln for ln in lines)

    def test_a_denied_token_is_BROKEN_not_an_empty_fleet(self, monkeypatch) -> None:
        """The DOA case. GITHUB_TOKEN cannot list self-hosted runners.

        This was written and verified against a local `gh` login that HAS admin
        rights; the production token does not. A 403 must read as "the census
        could not count" and never as "there are no runners".
        """

        class _Denied:
            returncode = 1
            stdout = ""
            stderr = "gh: Resource not accessible by integration (HTTP 403)"

        monkeypatch.setattr(census_mod.subprocess, "run", lambda *a, **k: _Denied())
        with pytest.raises(census_mod.CensusBroken, match="Administration:read"):
            census_mod.poll_runners("o/r")

    def test_a_drifted_payload_is_BROKEN_not_an_empty_fleet(self, monkeypatch) -> None:
        """`payload.get("runners") or []` would call a schema change an outage."""

        class _Drifted:
            returncode = 0
            stdout = '{"total_count": 8, "self_hosted_runners": []}'
            stderr = ""

        monkeypatch.setattr(census_mod.subprocess, "run", lambda *a, **k: _Drifted())
        with pytest.raises(census_mod.CensusBroken, match="runners"):
            census_mod.poll_runners("o/r")


class TestTheTwoCallsUseDifferentCredentials:
    """Least privilege, and a footgun that 403s if it regresses.

    Measured against the real PAT on 2026-09-01: it holds Administration:read
    (so it CAN list runners, which GITHUB_TOKEN never can) but not Actions:read
    (so it CANNOT list workflow runs). Handing one token to both calls fails
    whichever way round it is pointed.
    """

    def test_the_actions_call_uses_its_own_token_when_set(self, monkeypatch) -> None:
        monkeypatch.setenv("GH_TOKEN", "admin-scoped-pat")
        monkeypatch.setenv("GH_TOKEN_ACTIONS", "actions-scoped")
        env = census_mod._env_for(census_mod._ACTIONS_TOKEN_ENV)
        assert env["GH_TOKEN"] == "actions-scoped"

    def test_the_admin_pat_is_STRIPPED_rather_than_inherited(self, monkeypatch) -> None:
        """Inheriting it 403s, and the 403 reads like a broken check.

        The real cause would be that the wrong credential was handed over, so
        removing it lets `gh` fall back to its own login instead.
        """
        monkeypatch.setenv("GH_TOKEN", "admin-scoped-pat")
        monkeypatch.delenv("GH_TOKEN_ACTIONS", raising=False)
        env = census_mod._env_for(census_mod._ACTIONS_TOKEN_ENV)
        assert "GH_TOKEN" not in env

    def test_the_workflow_supplies_both(self) -> None:
        import yaml

        wf = yaml.safe_load((_REPO / ".github/workflows/runner-census.yml").read_text())
        env = next(
            s["env"] for s in wf["jobs"]["census"]["steps"] if "env" in s and "GH_TOKEN" in s["env"]
        )
        assert "RUNNER_CENSUS_TOKEN" in env["GH_TOKEN"], "the runner list needs the PAT"
        assert "GITHUB_TOKEN" in env["GH_TOKEN_ACTIONS"], "recency needs an Actions:read token"


class TestRollCallRecencyCannotShrug:
    """The fail-open path: every failure became None, and None left the verdict alone."""

    def test_an_unanswerable_recency_question_raises(self, monkeypatch) -> None:
        class _Failed:
            returncode = 1
            stdout = ""
            stderr = "gh: not accessible"

        monkeypatch.setattr(census_mod.subprocess, "run", lambda *a, **k: _Failed())
        with pytest.raises(census_mod.CensusBroken):
            census_mod.roll_call_age_hours("o/r", "nightly.yml")

    def test_a_workflow_that_never_completed_is_not_evidence_of_health(self, monkeypatch) -> None:
        class _Empty:
            returncode = 0
            stdout = "[]"
            stderr = ""

        monkeypatch.setattr(census_mod.subprocess, "run", lambda *a, **k: _Empty())
        with pytest.raises(census_mod.CensusBroken, match="NEVER completed"):
            census_mod.roll_call_age_hours("o/r", "nightly.yml")

    def test_it_asks_only_for_COMPLETED_runs(self, monkeypatch) -> None:
        """A QUEUED run has a fresh updatedAt.

        Under the 2026-09-01 condition — self-hosted jobs queued forever — a
        recency check over runs of ANY status reports "fresh" while the
        roll-call never completes: it passes in the state it exists to detect.
        """
        seen: dict = {}

        class _One:
            returncode = 0
            stdout = '[{"updatedAt": "2026-09-01T00:00:00Z", "conclusion": "success"}]'
            stderr = ""

        def _capture(cmd, *a, **k):
            seen["cmd"] = cmd
            return _One()

        monkeypatch.setattr(census_mod.subprocess, "run", _capture)
        census_mod.roll_call_age_hours("o/r", "nightly.yml")
        assert "--status" in seen["cmd"] and "completed" in seen["cmd"]


class TestTheCensusRunsOffTheFleet:
    """The premise, pinned. A census on the pool it counts is not a census."""

    def test_the_workflow_is_not_self_hosted(self) -> None:
        wf = yaml.safe_load((_REPO / ".github/workflows/runner-census.yml").read_text())
        for name, job in wf["jobs"].items():
            runs_on = job["runs-on"]
            targets = runs_on if isinstance(runs_on, list) else [runs_on]
            assert "self-hosted" not in targets, (
                f"job {name!r} runs on {runs_on!r} — the census must not share a "
                "failure domain with the fleet it counts"
            )

    def test_it_is_scheduled_not_only_manual(self) -> None:
        raw = (_REPO / ".github/workflows/runner-census.yml").read_text()
        wf = yaml.safe_load(raw)
        triggers = wf[True] if True in wf else wf["on"]
        assert "schedule" in triggers, "a manual-only census is a census nobody runs"
