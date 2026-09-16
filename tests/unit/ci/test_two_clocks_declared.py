"""ADR-029 — CI must run TWO calendars, and both must be DECLARED.

The premise that nearly shipped here was that CI runs UTC, on the evidence that
no workflow set ``TZ``. That inference is sound on a GitHub-hosted runner and
false on this repo's pool: the runners are ``runs-on: self-hosted`` on gmk, gmk
is ``America/New_York``, and an unset ``TZ`` simply inherits it. Verified
2026-09-16 by reading process environments rather than unit files —
``systemctl --user show -p Environment`` prints only what the unit DECLARES and
is blind to a ``set-environment`` export, so it is not cited as proof here
(``scripts/select_tz_sensitive_tests.py`` retracted it and two sibling files
went on quoting it; this is that retraction applied). What was read:
``timedatectl`` on gmk reports ``America/New_York (EDT, -0400)``; all eight
user-scope ``gh-runner*`` listeners have no ``TZ`` in
``/proc/<MainPID>/environ``; neither manager environment carries one
(``systemctl --user show-environment`` and ``systemctl show-environment``,
``grep -c '^TZ='`` -> 0 both); and the step shell of a job running at the time
had none either, with ``date +%Z`` -> ``EDT``.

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

import re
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
    parsed: dict = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    return parsed["jobs"]  # type: ignore[no-any-return]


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


def _tz_utc_run_body(jobs) -> str:
    steps = jobs["tz-utc"]["steps"]
    return "\n".join(s.get("run", "") for s in steps if isinstance(s, dict))


#: A shell assignment of ``TZ`` at the head of a COMMAND, in any of the spellings
#: that actually override a job-level env var.
#:
#: The first draft of this was ``re.match(r"\s*TZ=", ln)`` — anchored at the line
#: start only. Four panel legs (Kimi, GLM, Grok, DeepSeek) independently pointed
#: out that it misses ``export TZ=…``, ``env TZ=… uv run pytest``, and anything
#: after a ``;`` / ``&&`` / ``||``, which are the same override with the same
#: effect. Confirmed by running the predicate over each spelling before widening
#: it. The obvious widening — an unanchored ``\sTZ=`` — is WRONG in the other
#: direction: the step legitimately logs ``echo "… under TZ=$TZ"`` and would red
#: on its own log line forever. So: start-of-line or after a command separator,
#: optionally through ``export``/``env``. Verified against the real step body:
#: zero false positives on the three lines pinned below, and all SEVEN override
#: spellings caught. (Seven — the count of the parametrize list under
#: :func:`test_the_tz_assignment_pattern_catches_every_override_spelling`. This
#: comment said "nine" from 2026-09-12 until it was counted on 2026-09-16, in
#: the very sentence that presented itself as the verification of a fix.)
#:
#: AND IT IS STILL NOT ENOUGH, which is the honest part. Four more spellings
#: were demonstrated on 2026-09-16 that this pattern does not match and that do
#: override the clock — ``env FOO=1 TZ=…``, ``declare -x TZ=…``,
#: ``uv run env TZ=…``, and ``echo TZ=… >> "$GITHUB_ENV"`` in an earlier step —
#: plus one, ``os.environ.pop("TZ"); time.tzset()`` in a conftest, that is not
#: shell at all. Widening this regex again would just move the hole; a regex
#: cannot become a shell parser. What actually closes the class is observing
#: the clock from inside pytest, which
#: ``tests/unit/test_host_clock_basis.py::…::test_this_job_runs_on_the_clock_its_workflow_declared``
#: now does. This pattern is kept as the cheap, early, reviewer-facing half:
#: it catches the obvious spelling in review, in a file a human reads.
_TZ_ASSIGNMENT = re.compile(r"(?:^|[;&|])\s*(?:export\s+|env\s+)?TZ=")


def _branch_body(body: str, condition: str) -> str:
    """The lines of the ``if`` block whose condition contains ``condition``.

    Deliberately a small, dumb scanner rather than a shell parser: it takes the
    first line containing the condition and returns everything up to the next
    line whose stripped text is exactly ``fi``. The blocks it is pointed at are
    flat (no nesting), which is checked by the assertion that a block is found
    at all — a future nested rewrite makes this return too little and reds the
    caller, which is the safe direction for a gate.
    """
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if condition in line:
            for j in range(i + 1, len(lines)):
                if lines[j].strip() == "fi":
                    return "\n".join(lines[i : j + 1])
            break
    raise AssertionError(
        f"no `if ... {condition} ...; then ... fi` block found in the tz-utc run body — "
        "the guard this test pins has been restructured or removed"
    )


def _pytest_step_bodies(jobs) -> list[str]:
    """EVERY step in ``tz-utc`` that runs pytest, not just the first.

    A future refactor that splits the parallel and serial passes into separate
    steps would otherwise bind the negative assertions to whichever came first
    and let the other one do as it liked. (Panel round 4: GLM, Kimi.)
    """
    bodies = [
        step["run"]
        for step in jobs["tz-utc"]["steps"]
        if isinstance(step, dict) and "uv run pytest" in (step.get("run") or "")
    ]
    assert bodies, "no step in the tz-utc job runs pytest — the leg runs nothing"
    return [str(b) for b in bodies]


def test_the_pytest_step_does_not_reassign_the_clock_inline(jobs):
    """A job-level ``TZ`` can be overridden by a plain shell assignment.

    ``TZ=America/New_York uv run pytest …`` inside the run body puts pytest on
    the SAME calendar as the `test` shards while every other check stays green:
    the guard ran in an earlier process and saw the job env, there is no
    step-level ``env:`` for ``test_no_step_overrides_the_utc_leg_clock`` to
    catch, and the selection is still its full size. The leg would run, cost its
    runner minutes, report success, and compare nothing. (Panel round 3,
    OpenAI; widened to `export`/`env`/post-separator forms in round 4.)
    """
    offenders = [
        ln
        for body in _pytest_step_bodies(jobs)
        for ln in body.splitlines()
        if _TZ_ASSIGNMENT.search(ln)
    ]
    assert not offenders, (
        "the pytest step assigns TZ inline, which overrides the job-level "
        f"TZ=UTC this job exists to apply: {offenders}"
    )


@pytest.mark.parametrize(
    "line",
    [
        "TZ=America/New_York uv run pytest x",
        "  TZ=America/New_York uv run pytest x",
        "export TZ=America/New_York",
        "env TZ=America/New_York uv run pytest x",
        "cd /tmp && TZ=America/New_York uv run pytest x",
        "x=1; TZ=America/New_York uv run pytest x",
        "foo || TZ=UTC bar",
    ],
)
def test_the_tz_assignment_pattern_catches_every_override_spelling(line):
    """The guard above is only as good as this pattern, so pin the pattern.

    Every line here overrides a job-level ``TZ`` for the command that follows.
    The first draft caught only the first two. A gate whose predicate is not
    itself tested is a gate that quietly stops matching.
    """
    assert _TZ_ASSIGNMENT.search(line), f"override spelling not caught: {line!r}"


@pytest.mark.parametrize(
    "line",
    [
        'echo "running ${#tests[@]} files under TZ=$TZ"',
        "floor=$(uv run python scripts/select_tz_sensitive_tests.py --floor)",
        '  uv run pytest "${tests[@]}" -q -n 2 -p no:randomly',
    ],
)
def test_the_tz_assignment_pattern_does_not_red_on_the_real_body(line):
    """...and the other half: it must not fire on lines the step really contains.

    The step logs ``echo "… under TZ=$TZ"``. An unanchored ``\\sTZ=`` — the
    obvious way to catch `export` — reds on that line forever, which is how a
    gate gets deleted rather than fixed.
    """
    assert not _TZ_ASSIGNMENT.search(line), f"false positive on: {line!r}"


def test_the_utc_leg_runs_the_selection_and_not_a_bare_pytest(jobs):
    """An empty file list would make ``pytest`` fall back to ``testpaths`` and run
    something else entirely while still being able to report success. The job
    must therefore refuse a short selection rather than expand it."""
    body = _tz_utc_run_body(jobs)
    assert "mapfile -t tests" in body, "the file list must be read into an array"
    assert '"${tests[@]}"' in body, (
        "the array must be passed QUOTED — unquoted $(cat ...) on an empty "
        "selection expands to nothing and pytest then collects testpaths"
    )
    assert not any("$(cat " in b for b in _pytest_step_bodies(jobs)), (
        "no command substitution on the file list: that is the fail-open shape "
        "this job was rewritten to remove"
    )


def test_the_floor_is_compared_and_not_merely_fetched(jobs):
    """Panel round 2: the earlier version of this test accepted the mere string
    ``--floor``, so deleting the comparison while keeping ``floor=$(... --floor)``
    for the log line left the test green and the fail-open path reopened. Pin
    the PREDICATE, not the fetch.

    The numeric validation is pinned too, because ``[ 5 -lt "" ]`` exits 2 and a
    non-zero ``if`` condition is merely false — ``set -e`` does not fire inside
    an ``if`` — so an unvalidated floor falls through to pytest.
    """
    body = _tz_utc_run_body(jobs)
    assert "--floor" in body, "the floor must come from the script, not a literal"
    assert '-lt "$floor"' in body, (
        "the fetched floor must actually be COMPARED against the selection size"
    )
    assert "*[!0-9]*" in body, (
        "the floor must be validated as numeric before the comparison, or a "
        "blank floor silently skips the rejection branch"
    )
    # NOT a bare `"exit 1" in body`. That was the assertion here until
    # 2026-09-16, and it is satisfied by the OTHER two rejection branches: with
    # the below-floor branch changed to `exit 0`, a short selection ended the
    # step successfully and all 18 tests in this file stayed green (measured
    # before fixing). A gate that accepts a string from somewhere else in the
    # file is checking that the word appears, not that the branch rejects.
    rejection = _branch_body(body, '-lt "$floor"')
    assert "exit 1" in rejection, (
        "the BELOW-FLOOR branch must exit non-zero. Found instead:\n"
        f"{rejection}\nA rejection branch that returns 0 is not a rejection — the "
        "step would go on to run a selection it had just declared too small."
    )


def test_the_utc_guard_still_asserts_the_offset(jobs):
    """The guard is what separates "TZ honoured" from "host is already UTC".

    Stripping its offset check while keeping the ``os.environ`` check would pass
    on an Eastern host that ignored ``TZ`` — the job would then run the whole
    selection on the SAME calendar as the `test` shards and report green, which
    is precisely the theatre this leg was rewritten to stop being.
    """
    body = _tz_utc_run_body(jobs)
    assert "dt.timedelta(0)" in body, (
        "the guard must assert the process offset is really 0, not just that the TZ env var was set"
    )
    assert 'os.environ.get("TZ")' in body, (
        "the guard must assert the env var too — on a host that is already UTC "
        "the offset check alone cannot tell the two cases apart"
    )


def test_no_step_overrides_the_utc_leg_clock(jobs):
    """A step-level ``env: TZ:`` beats the job-level one in GitHub Actions, and
    the guard runs in an EARLIER process, so it would not see the override. That
    combination would leave every check green with pytest on the wrong calendar.
    """
    for step in jobs["tz-utc"]["steps"]:
        if not isinstance(step, dict):
            continue
        step_env = step.get("env") or {}
        assert "TZ" not in step_env, (
            f"step {step.get('name')!r} sets TZ at step level, which overrides the "
            "job-level TZ=UTC that this whole job exists to apply"
        )
