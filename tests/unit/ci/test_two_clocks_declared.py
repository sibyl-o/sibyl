"""ADR-029 — CI must run TWO calendars, and both must be DECLARED.

The premise that nearly shipped here was that CI runs UTC, on the evidence that
no workflow set ``TZ``. That inference is sound on a GitHub-hosted runner and
false on this repo's pool: the runners are ``runs-on: self-hosted`` on gmk, gmk
is ``America/New_York``, and an unset ``TZ`` simply inherits it. Verified
2026-09-11 — ``timedatectl show -p Timezone`` on gmk returns
``America/New_York``; ``systemctl --user show -p Environment
gh-runner-2.service`` lists PATH/TMPDIR/TEMP/TMP and no ``TZ``; the live
runner's ``/proc/<MainPID>/environ`` contains no ``TZ`` entry.

So an "Eastern leg" would have duplicated the clock CI already had and tested
nothing. The gate that exists now is the reverse: ``test`` pins Eastern (the
clock it always had, now said out loud) and ``tz-utc`` runs UTC (the clock
nothing here has ever run).

These tests pin the PAIR, because the failure mode is silent in both directions:

* delete either ``TZ`` and that job's calendar goes back to being whatever
  ``/etc/timezone`` on the runner box says — which is how this was ambiguous in
  the first place;
* set them to the SAME zone — by editing either one, or by someone "fixing" the
  new job to match its neighbours — and there is once again one clock, with two
  jobs' worth of runtime and a name that claims otherwise.

A test, not a comment, because a comment cannot fail.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

CI_YML = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml"

#: job name -> the zone it must declare.
REQUIRED_CLOCKS = {
    "test": "America/New_York",
    "tz-utc": "UTC",
}


@pytest.fixture(scope="module")
def jobs() -> dict:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]


@pytest.mark.parametrize(("job", "zone"), sorted(REQUIRED_CLOCKS.items()))
def test_the_job_declares_its_clock(jobs, job, zone):
    assert job in jobs, f"ci.yml job {job!r} is gone; the two-clock pair is broken"
    env = jobs[job].get("env") or {}
    assert env.get("TZ") == zone, (
        f"job {job!r} must declare TZ={zone!r}, got {env.get('TZ')!r}. An unset TZ "
        "does NOT mean UTC on this pool — it inherits the runner host's zone "
        "(gmk is America/New_York), which is exactly the ambiguity this pins shut."
    )


def test_the_two_clocks_actually_differ(jobs):
    """The point is the DIFFERENCE. Same zone twice is one clock and a lie."""
    zones = {job: (jobs[job].get("env") or {}).get("TZ") for job in REQUIRED_CLOCKS}
    assert len(set(zones.values())) == 2, (
        f"both gating pytest jobs are on the same calendar: {zones}. Two jobs on "
        "one clock costs twice the runner time and tests exactly what one did."
    )


def test_the_utc_leg_runs_the_selection_and_not_a_bare_pytest(jobs):
    """An empty file list would make ``pytest`` fall back to ``testpaths`` and run
    something else entirely while still being able to report success. The job
    must therefore refuse a short selection rather than expand it."""
    steps = jobs["tz-utc"]["steps"]
    body = "\n".join(s.get("run", "") for s in steps if isinstance(s, dict))
    assert "mapfile -t tests" in body, "the file list must be read into an array"
    assert '"${tests[@]}"' in body, (
        "the array must be passed QUOTED — unquoted $(cat ...) on an empty "
        "selection expands to nothing and pytest then collects testpaths"
    )
    assert "--floor" in body, (
        "the job must assert the selection size against the script's own FLOOR "
        "rather than against a second copy of the number"
    )
