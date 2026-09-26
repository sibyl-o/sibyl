"""C10: a drift checker that could not RUN is a SKIP, never "portal API drift".

At main ``c12fd5f77`` the portal matched its declared spec: the checker exited 0 with
the dashboard extra installed, and CI's own C10 gate (lint job, ``--strict-added``) was
green. Yet the v1.1 scorecard of 2026-09-26T17:44:55Z read ``C10 FAIL portal API
drift``. It ran in a worktree whose venv a plain ``uv run`` had created with no extras,
so ``create_app`` raised ``ModuleNotFoundError: No module named 'fastapi'``, the
process exited 1, and ``check_c10`` (``>/dev/null 2>&1``, then "any non-zero is
drift") reported the crash as drift. rc 1 is also what the checker returns for drift,
and for every ``SystemExit(<message>)`` it raises while loading, so the exit code
alone cannot tell a verdict from a failure to reach one.

The fix has three parts:

- the checker's ``--json`` report is the proof it ran to a verdict. With no report,
  C10 is SKIP;
- C10 asks uv for the ``dashboard`` extra its import needs, as CI's lint job does;
- C10 runs ``--strict-added``, the same criterion CI's lint job enforces. ADR-006's C10
  reads "the OpenAPI spec covers all live dashboard routes", and only an ADDED
  (served, undeclared) route breaks that.

The harness is bound to the real checker. Each report replayed through the fake ``uv``
is captured from ``scripts/check_portal_api_drift.py --strict-added --json`` itself,
run on a fixture app and a fixture declared spec. So the parser reads the checker's own
output shape and exit code, not a transcription of them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"
_CHECKER = _REPO / "scripts" / "check_portal_api_drift.py"

CHECKER_ARGV = (
    "run --extra dashboard python scripts/check_portal_api_drift.py "
    "--from-import sibyl.monitoring.ops_dashboard --strict-added --json"
)

# The traceback the 17:44:55Z run hit, reproduced 2026-09-26 in that worktree's venv
# (created 13:44:46 by a plain `uv run`, no extras).
NO_FASTAPI = (
    "Traceback (most recent call last):\n"
    '  File "scripts/check_portal_api_drift.py", line 99, in load_actual_from_import\n'
    '  File "src/sibyl/monitoring/ops_dashboard.py", line 2462, in create_app\n'
    "ModuleNotFoundError: No module named 'fastapi'\n"
)

# ── the real checker, on fixtures ──────────────────────────────────────────────


def _op(*params: str) -> dict:
    return {
        "tags": ["portal"],
        "parameters": [{"name": p, "in": "query"} for p in params],
        "responses": {"200": {"description": "ok"}},
    }


def _spec(**paths: dict) -> dict:
    return {"openapi": "3.1.0", "paths": {f"/api/portal/{k}": v for k, v in paths.items()}}


DECLARED = _spec(a={"get": _op("x")}, b={"get": _op()})
# /openapi.json is one of the checker's DECLARED_OMISSIONS: served, counted in n_actual,
# never diffed. So a clean app shows 2 declared / 3 live, and a swapped count is visible.
_OPENAPI = {"/openapi.json": {"get": _op()}}
LIVE_CLEAN = {"openapi": "3.1.0", "paths": {**DECLARED["paths"], **_OPENAPI}}
LIVE_CHANGED = {
    "openapi": "3.1.0",
    "paths": {**_spec(a={"get": _op("x", "if-none-match")}, b={"get": _op()})["paths"], **_OPENAPI},
}
LIVE_ADDED = {"openapi": "3.1.0", "paths": {**LIVE_CLEAN["paths"], "/api/portal/c": {"get": _op()}}}
LIVE_REMOVED = _spec(a={"get": _op("x")})
# b REMOVED, c and d ADDED: the counts differ, so each part must carry its own.
LIVE_MIXED = _spec(a={"get": _op("x")}, c={"get": _op()}, d={"get": _op()})
# Six declared routes the app no longer serves: the detail names five, then "…".
DECLARED_MANY = _spec(**{f"r{i}": {"get": _op()} for i in range(1, 8)})
LIVE_ONE_OF_MANY = _spec(r1={"get": _op()})


def _real_report(tmp_path: Path, live: dict, declared: dict = DECLARED) -> tuple[str, int]:
    """(stdout, rc) of the REAL checker, invoked as the scorecard invokes it
    (``--strict-added --json``), on a fixture app serving ``live`` and a fixture
    declared spec. No fastapi: the fixture factory's ``openapi()`` returns ``live``."""
    work = tmp_path / "checker"
    work.mkdir(exist_ok=True)
    (work / "live.json").write_text(json.dumps(live))
    (work / "declared.yaml").write_text(json.dumps(declared))  # JSON is valid YAML
    (work / "c10_fixture_app.py").write_text(
        "import json\n"
        "class _App:\n"
        "    def openapi(self):\n"
        f"        return json.load(open({str(work / 'live.json')!r}))\n"
        "def create_app():\n"
        "    return _App()\n"
    )
    env = dict(os.environ, PYTHONPATH=str(work))
    proc = subprocess.run(
        [
            sys.executable,
            str(_CHECKER),
            "--from-import",
            "c10_fixture_app",
            "--declared",
            str(work / "declared.yaml"),
            "--strict-added",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(work),
        timeout=60,
    )
    return proc.stdout, proc.returncode


# ── the scorecard's check_c10, through a fake uv ──────────────────────────────


def _c10_all(
    tmp_path: Path, *, stdout: str = "", stderr: str = "", rc: int = 0
) -> tuple[str, str, str]:
    """(status, detail, everything ELSE the process printed) for check_c10 alone, with
    a fake ``uv`` that logs its argv, prints ``stdout``/``stderr`` and exits ``rc``.
    The fake never runs anything."""
    fake = tmp_path / "fakeuv"
    bindir = fake / "bin"
    bindir.mkdir(parents=True)
    (fake / "out").write_text(stdout)
    (fake / "err").write_text(stderr)
    uv = bindir / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{fake}/argv.log"\n'
        f'cat "{fake}/out"\n'
        f'cat "{fake}/err" >&2\n'
        f"exit {rc}\n"
    )
    uv.chmod(0o755)
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
    snippet = (
        "check_c10\n"
        'for i in "${!GATES[@]}"; do [ "${GATES[$i]}" = C10 ] && '
        'printf "ROW\\t%s\\t%s\\n" "${STATUSES[$i]}" "${DETAILS[$i]}"; done\n'
    )
    proc = subprocess.run(
        ["bash", "-c", 'source "$0" --v11 --remote fakehost\n' + snippet, str(_SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(_REPO),
        timeout=60,
    )
    lines = proc.stdout.splitlines()
    rows = [ln.split("\t", 2) for ln in lines if ln.startswith("ROW\t")]
    assert len(rows) == 1, (proc.stdout, proc.stderr)
    _, status, detail = rows[0]
    rest = "\n".join(ln for ln in lines if not ln.startswith("ROW\t"))
    return status, detail, rest + proc.stderr


def _c10(tmp_path: Path, **kw) -> tuple[str, str]:
    status, detail, _ = _c10_all(tmp_path, **kw)
    return status, detail


def _replayed(tmp_path: Path, live: dict, **kw) -> tuple[str, str, int]:
    """check_c10 on the real checker's report for ``live``: (status, detail, its rc)."""
    out, rc = _real_report(tmp_path, live, **kw)
    status, detail = _c10(tmp_path, stdout=out, rc=rc)
    return status, detail, rc


# ── the defect: a checker that could not run ───────────────────────────────────


def test_a_checker_that_crashed_on_import_is_skip_not_drift(tmp_path):
    status, detail = _c10(tmp_path, stderr=NO_FASTAPI, rc=1)
    assert status == "SKIP"
    assert "no JSON report" in detail
    assert "portal API drift" not in detail


def test_a_load_failure_message_with_rc_1_is_skip(tmp_path):
    """The checker's own SystemExit(<message>) on a failed import also exits 1."""
    msg = "failed to import sibyl.monitoring.ops_dashboard: No module named 'fastapi'\n"
    status, _ = _c10(tmp_path, stderr=msg, rc=1)
    assert status == "SKIP"


def test_rc_zero_without_a_report_is_skip_never_a_vacuous_pass(tmp_path):
    status, _ = _c10(tmp_path, stdout="declared endpoints: 129\n", rc=0)
    assert status == "SKIP"


def test_unrecognised_stderr_is_never_printed(tmp_path):
    """Not in the detail, and not on the scorecard's own stdout or stderr either."""
    secret = "postgresql://sibyl:hunter2-must-never-print@db/sibyl"
    status, detail, rest = _c10_all(tmp_path, stderr=f"OperationalError: {secret}\n", rc=1)
    assert status == "SKIP"
    assert "hunter2" not in detail
    assert "hunter2" not in rest


@pytest.mark.parametrize("key", ["added", "removed", "changed", "n_declared", "n_actual"])
def test_a_report_missing_any_field_is_skip(tmp_path, key):
    out, rc = _real_report(tmp_path, LIVE_CLEAN)
    report = json.loads(out)
    del report[key]
    status, _ = _c10(tmp_path, stdout=json.dumps(report), rc=rc)
    assert status == "SKIP"


def test_json_that_is_not_the_checkers_report_is_skip(tmp_path):
    status, _ = _c10(tmp_path, stdout='{"status": "ok"}\n', rc=0)
    assert status == "SKIP"


# ── verdicts read from the checker's own report ────────────────────────────────


def test_a_clean_report_is_pass(tmp_path):
    status, detail, rc = _replayed(tmp_path, LIVE_CLEAN)
    assert rc == 0
    assert status == "PASS"
    assert "2 declared / 3 live" in detail


def test_changed_only_is_pass_and_counted_as_a_warning(tmp_path):
    status, detail, rc = _replayed(tmp_path, LIVE_CHANGED)
    assert rc == 0
    assert status == "PASS"
    assert "1 CHANGED" in detail


def test_an_added_undeclared_route_is_fail_and_named(tmp_path):
    """--strict-added: the spec must cover every live route (ADR-006 C10, CI's gate).
    Its control is test_a_clean_report_is_pass: the same app without route c."""
    status, detail, rc = _replayed(tmp_path, LIVE_ADDED)
    assert rc == 1
    assert status == "FAIL"
    assert "1 ADDED (served, not declared): GET /api/portal/c" in detail
    assert "REMOVED" not in detail  # an empty part is left out, not "0 REMOVED: "


def test_removed_routes_are_fail_and_named(tmp_path):
    status, detail, rc = _replayed(tmp_path, LIVE_REMOVED)
    assert rc == 1
    assert status == "FAIL"
    assert "1 REMOVED (declared, not served): GET /api/portal/b" in detail
    assert "ADDED" not in detail  # an empty part is left out, not "0 ADDED: "


def test_removed_and_added_are_each_counted_and_named(tmp_path):
    status, detail, rc = _replayed(tmp_path, LIVE_MIXED)
    assert rc == 1
    assert status == "FAIL"
    assert "1 REMOVED (declared, not served): GET /api/portal/b" in detail
    assert "2 ADDED (served, not declared): GET /api/portal/c, GET /api/portal/d" in detail


def test_more_than_five_routes_names_five_then_an_ellipsis(tmp_path):
    status, detail, rc = _replayed(tmp_path, LIVE_ONE_OF_MANY, declared=DECLARED_MANY)
    assert rc == 1
    assert status == "FAIL"
    assert "6 REMOVED" in detail
    named = [f"GET /api/portal/r{i}" for i in range(2, 8)]
    assert all(n in detail for n in named[:5])
    assert named[5] not in detail
    assert f"{named[4]}, …" in detail


@pytest.mark.parametrize(
    ("live", "rc", "counts"),
    [
        (LIVE_REMOVED, 0, "rc=0, 1 REMOVED, 0 ADDED"),
        (LIVE_ADDED, 0, "rc=0, 0 REMOVED, 1 ADDED"),
        (LIVE_CLEAN, 1, "rc=1, 0 REMOVED, 0 ADDED"),
        (LIVE_REMOVED, 2, "rc=2, 1 REMOVED, 0 ADDED"),
        (LIVE_CLEAN, 2, "rc=2, 0 REMOVED, 0 ADDED"),
    ],
    ids=["removed-but-rc0", "added-but-rc0", "clean-but-rc1", "removed-but-rc2", "clean-but-rc2"],
)
def test_a_report_contradicting_its_exit_code_is_skip(tmp_path, live, rc, counts):
    """Under --strict-added the checker fails exactly on REMOVED or ADDED. A report and
    an exit code that disagree mean the policy moved or the run broke after printing:
    no verdict. The detail carries what disagreed."""
    out, _ = _real_report(tmp_path, live)
    status, detail = _c10(tmp_path, stdout=out, rc=rc)
    assert status == "SKIP"
    assert "disagree" in detail
    assert counts in detail


# ── the environment and the criterion the check runs ───────────────────────────


def test_the_check_runs_cis_criterion_with_its_extra_and_the_json_report(tmp_path):
    out, rc = _real_report(tmp_path, LIVE_CLEAN)
    _c10(tmp_path, stdout=out, rc=rc)
    assert (tmp_path / "fakeuv" / "argv.log").read_text().splitlines() == [CHECKER_ARGV]


def test_the_scorecard_and_ci_run_the_same_drift_criterion():
    """One criterion, one definition: CI's lint-job gate uses the same checker flags."""
    ci = (_REPO / ".github" / "workflows" / "test.yml").read_text()
    runs = [ln.strip() for ln in ci.splitlines() if "check_portal_api_drift.py" in ln]
    assert runs == [
        "run: uv run python scripts/check_portal_api_drift.py "
        "--from-import sibyl.monitoring.ops_dashboard --strict-added"
    ]
    flags = runs[0].split("check_portal_api_drift.py ", 1)[1]
    assert f"check_portal_api_drift.py {flags} --json" in CHECKER_ARGV


def test_no_uv_is_skip(tmp_path):
    env = dict(os.environ, PATH="/usr/bin:/bin")
    proc = subprocess.run(
        [
            "bash",
            "-c",
            'source "$0" --v11 --remote fakehost\ncheck_c10\n'
            'printf "ROW\\t%s\\t%s\\n" "${STATUSES[0]}" "${DETAILS[0]}"\n',
            str(_SCRIPT),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(_REPO),
        timeout=60,
    )
    row = [ln.split("\t", 2) for ln in proc.stdout.splitlines() if ln.startswith("ROW\t")]
    assert row, (proc.stdout, proc.stderr)
    _, status, detail = row[0]
    assert status == "SKIP"
    # The guard's own reason, not the no-report path it would otherwise fall into.
    assert detail == "uv not available to run the drift check"
