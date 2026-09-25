"""M4: "no MLB model in production" is a KNOWN state, so it is FAIL, not an ssh/env/DB SKIP.

``check_mlb_live_secondary.py`` without ``--candidate`` resolves the registry's
production model. mlb has none since mlb_20260712 was revoked (2026-08-08), so the
script raises ``SystemExit("no production model in registry for domain=mlb")``: rc 1,
the message on STDERR, and no VERDICT line (#2333's measurement, issue comment
5835172853). ``run_remote`` is ``ssh … 2>/dev/null``, so ``check_m4`` never saw that
message. It reported "produced no VERDICT line (ssh/env/DB?)", a possible
infrastructure fault, for a state the registry states plainly.

ADR-026's M4 row: "≥1 gate-passing auto-promotion whose pre-declared live check
rendered PASS — satisfied by EITHER mlb_20260712's look-1 PASS OR a subsequent
promotion passing the ADR-025 §4 forward gate. INSUFFICIENT_N / ACCUMULATING =
pending, not met." With no model in production, M4 is further from met than pending,
which already records FAIL.

The harness is faithful to the stderr routing. The fake ``ssh`` EXECUTES the remote
string in bash, so the remote side's own redirections apply as over real ssh. A fake
``.venv/bin/python`` under a temp ``REMOTE_REPO`` writes to stdout and stderr like the
real script. Each non-control test fails on a5a500a03.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"
NO_PROD = "no production model in registry for domain=mlb"
SECRET = "hunter2-must-never-print"


def _fake(
    tmp_path: Path,
    *,
    stdout: str = "",
    stderr: str = "",
    rc: int = 0,
    ssh_down: bool = False,
    env_file: str = "",
) -> tuple[dict, Path]:
    """A PATH with a fake ssh, and a fake repo whose python prints ``stdout``/``stderr``
    and exits ``rc``. ``env_file`` stands in for /etc/sibyl/env (the fake ssh
    substitutes its path, as the remote side would source it)."""
    repo = tmp_path / "repo"
    (repo / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / "py.out").write_text(stdout)
    (tmp_path / "py.err").write_text(stderr)
    (tmp_path / "fake.env").write_text(env_file)
    py = repo / ".venv" / "bin" / "python"
    py.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{tmp_path}/py_argv.log"\n'
        f'cat "{tmp_path}/py.out"\n'
        f'cat "{tmp_path}/py.err" >&2\n'
        f"exit {rc}\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text(
        "#!/usr/bin/env bash\n"
        + (
            "echo 'ssh: connect to host fakehost port 22: Connection refused' >&2\nexit 255\n"
            if ssh_down
            else ""
        )
        + 'while [ "$1" = -o ]; do shift 2; done\n'
        + "shift\n"  # the host
        + 'cmd="$*"\n'
        + f'printf "%s\\n" "$cmd" >> "{tmp_path}/ssh_cmd.log"\n'
        + f'cmd="${{cmd//\\/etc\\/sibyl\\/env/{tmp_path}/fake.env}}"\n'
        + 'exec bash -c "$cmd"\n'
    )
    for f in (py, ssh):
        f.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    return env, repo


def _m4(
    tmp_path: Path, *, baseline: str = "market", report: bool = False, **fake
) -> tuple[str, str, str]:
    """(status, detail, everything the process printed) for check_m4 alone."""
    env, repo = _fake(tmp_path, **fake)
    env["M4_BASELINE"] = baseline
    snippet = (
        f'REMOTE_REPO="{repo}"\ncheck_m4\n'
        'for i in "${!GATES[@]}"; do [ "${GATES[$i]}" = M4 ] && '
        'printf "ROW\\t%s\\t%s\\n" "${STATUSES[$i]}" "${DETAILS[$i]}"; done\n'
        + ("print_scorecard || true\n" if report else "")
    )
    proc = subprocess.run(
        ["bash", "-c", 'source "$0" --v11 --remote fakehost\n' + snippet, str(_SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(_REPO),
        timeout=60,
    )
    rows = [ln.split("\t", 2) for ln in proc.stdout.splitlines() if ln.startswith("ROW\t")]
    assert len(rows) == 1, (proc.stdout, proc.stderr)
    _, status, detail = rows[0]
    return status, detail, proc.stdout + proc.stderr


# ── the known state ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("baseline", ["market", "forward"])
def test_no_production_model_is_fail_not_an_infrastructure_skip(tmp_path, baseline):
    status, detail, _ = _m4(tmp_path, baseline=baseline, stderr=NO_PROD + "\n", rc=1)
    assert status == "FAIL"
    assert detail == (
        f"no MLB model in production (check_mlb_live_secondary: '{NO_PROD}'): M4 needs "
        "the NEXT gate-passing promotion to PASS its live check (ADR-025 §4 forward "
        "gate; M4_BASELINE=forward)"
    )


def test_the_matched_message_is_the_scripts_own(monkeypatch):
    """Bound to the script, not transcribed: _resolve_candidate with an empty registry
    raises exactly the message check_m4 matches."""
    spec = importlib.util.spec_from_file_location(
        "check_mlb_live_secondary", _REPO / "scripts" / "check_mlb_live_secondary.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_resolve_one", lambda db, domain, status: None)
    with pytest.raises(SystemExit) as exc:
        mod._resolve_candidate(object(), "mlb", None)
    assert str(exc.value) == NO_PROD
    constant = subprocess.run(
        [
            "bash",
            "-c",
            'source "$0" --v11 --remote fakehost\nprintf "%s" "$M4_NO_PRODUCTION"',
            str(_SCRIPT),
        ],
        capture_output=True,
        text=True,
        cwd=str(_REPO),
        timeout=60,
    ).stdout
    assert constant == NO_PROD


def test_2_and_1_is_only_on_the_python_link(tmp_path):
    """The env-sourcing link keeps its own 2>/dev/null. Stderr is merged for the
    script's command ONLY."""
    _m4(tmp_path, stderr=NO_PROD + "\n", rc=1)
    (sent,) = (tmp_path / "ssh_cmd.log").read_text().splitlines()
    assert ". /etc/sibyl/env 2>/dev/null; set +a;" in sent
    assert sent.endswith("--brier-ceiling 0.25 2>&1")
    assert sent.count("2>&1") == 1


# ── what must stay SKIP ────────────────────────────────────────────────────────


def test_ssh_down_stays_skip(tmp_path):
    status, detail, _ = _m4(tmp_path, ssh_down=True)
    assert status == "SKIP" and "(ssh/env/DB?)" in detail


def test_a_db_traceback_stays_skip(tmp_path):
    tb = (
        "Traceback (most recent call last):\n"
        '  File "scripts/check_mlb_live_secondary.py", line 90, in _resolve_candidate\n'
        "psycopg2.OperationalError: could not connect to server\n"
    )
    status, detail, _ = _m4(tmp_path, stderr=tb, rc=1)
    assert status == "SKIP" and "(ssh/env/DB?)" in detail


@pytest.mark.parametrize(
    "line",
    [
        "no production model in registry for domain=nhl",
        "no production model in registry for domain=mlb (retrying)",
        "WARNING: no production model in registry for domain=mlb",
    ],
    ids=["other-domain", "trailing-text", "leading-text"],
)
def test_a_near_miss_message_stays_skip(tmp_path, line):
    """Only the exact full line is the known state. Anything else is an unknown one."""
    status, detail, _ = _m4(tmp_path, stderr=line + "\n", rc=1)
    assert status == "SKIP" and "(ssh/env/DB?)" in detail


# ── the verdicts are unchanged (controls: pass on a5a500a03) ────────────────────


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_control_a_verdict_line_still_maps_as_before(tmp_path, verdict):
    status, detail, _ = _m4(tmp_path, stdout=f"  VERDICT: {verdict}\n")
    assert status == verdict
    assert detail.startswith(f"live-secondary VERDICT: {verdict} (baseline=market)")


# ── merged stderr never carries the env file into the report (tau's safety pin) ──

BROKEN_ENV = f"SIBYL_SAFE=1\nSIBYL_API_TOKEN={SECRET} (\n"


def test_control_the_broken_env_file_does_print_its_secret_when_sourced():
    """The secret test below is not vacuous: sourcing this env file UNSUPPRESSED
    really prints the secret line on stderr."""
    proc = subprocess.run(
        ["bash", "-c", f'. /dev/stdin <<"EOF"\n{BROKEN_ENV}EOF'],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert SECRET in proc.stderr


@pytest.mark.parametrize(
    ("py_err", "expect"),
    [(NO_PROD + "\n", "FAIL"), (f"leaked {SECRET} from somewhere\n", "SKIP")],
    ids=["no-production", "secret-in-script-stderr"],
)
def test_no_secret_reaches_a_reason_or_the_report(tmp_path, py_err, expect):
    status, detail, printed = _m4(tmp_path, report=True, env_file=BROKEN_ENV, stderr=py_err, rc=1)
    assert status == expect
    assert SECRET not in detail
    assert SECRET not in printed, "the merged stderr is parsed, never echoed"
