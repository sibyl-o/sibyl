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

The script's stderr must reach ``check_m4`` without ever reaching the VERDICT parser.
A plain ``2>&1`` (round 1) let a stderr ``VERDICT: PASS`` line pass M4, and put a
stderr ``VERDICT: <anything>`` line's text into the recorded reason. The remote side
now prints the script's stdout, then its stderr with every line tagged ``STDERR: ``,
so VERDICT is read from stdout only.

The harness is faithful to the stderr routing. The fake ``ssh`` EXECUTES the remote
string in bash, so the remote side's own redirections apply as over real ssh. A fake
``.venv/bin/python`` under a temp ``REMOTE_REPO`` writes to stdout and stderr like the
real script.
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
MARKET_ARGV = (
    "scripts/check_mlb_live_secondary.py --baseline market --n-target 100 "
    "--tolerance 0.01 --brier-ceiling 0.25"
)
FORWARD_ARGV = "scripts/check_mlb_live_secondary.py --baseline forward"


def _fake(
    tmp_path: Path,
    *,
    stdout: str = "",
    stderr: str = "",
    rc: int = 0,
    ssh_down: bool = False,
    env_file: str = "",
    sleep: float = 0,
    mktemp_dir: Path | None = None,
    remote_shell: str = "bash",
) -> tuple[dict, Path]:
    """A PATH with a fake ssh, and a fake repo whose python prints ``stdout``/``stderr``,
    sleeps ``sleep`` seconds, and exits ``rc``. ``env_file`` stands in for
    /etc/sibyl/env (the fake ssh substitutes its path, as the remote side would source
    it). The fake ssh writes the remote shell's pid to ``ssh.pid``: it EXECs that
    shell, so the pid is the remote side's own. ``mktemp_dir`` puts a fake ``mktemp``
    on the remote PATH that creates its file there and logs it to ``mktemp.log``
    (macOS's /usr/bin/mktemp ignores TMPDIR, so the real one cannot be pointed at a
    test directory). ``remote_shell`` runs the remote command, as the remote user's
    login shell would."""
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
        f'cat "{tmp_path}/py.err" >&2\n' + (f"sleep {sleep}\n" if sleep else "") + f"exit {rc}\n"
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
        + f'echo $$ > "{tmp_path}/ssh.pid"\n'
        + f'exec {remote_shell} -c "$cmd"\n'
    )
    fakes = [py, ssh]
    if mktemp_dir is not None:
        mk = bindir / "mktemp"
        mk.write_text(
            "#!/usr/bin/env bash\n"
            f'f="{mktemp_dir}/tmp.$$"\n'
            ': > "$f"\n'
            f'echo "$f" >> "{tmp_path}/mktemp.log"\n'
            'echo "$f"\n'
        )
        fakes.append(mk)
    for f in fakes:
        f.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    return env, repo


def _m4_call(
    tmp_path: Path,
    *,
    baseline: str | None = "market",
    report: bool = False,
    **fake,
) -> tuple[list[str], dict]:
    """The argv and env that run check_m4 alone and print its row. ``baseline=None``
    leaves M4_BASELINE unset, so the script's own default applies."""
    env, repo = _fake(tmp_path, **fake)
    env.pop("M4_BASELINE", None)
    if baseline is not None:
        env["M4_BASELINE"] = baseline
    snippet = (
        f'REMOTE_REPO="{repo}"\ncheck_m4\n'
        'for i in "${!GATES[@]}"; do [ "${GATES[$i]}" = M4 ] && '
        'printf "ROW\\t%s\\t%s\\n" "${STATUSES[$i]}" "${DETAILS[$i]}"; done\n'
        + ("print_scorecard || true\n" if report else "")
    )
    return ["bash", "-c", 'source "$0" --v11 --remote fakehost\n' + snippet, str(_SCRIPT)], env


def _m4(tmp_path: Path, **kw) -> tuple[str, str, str]:
    """(status, detail, everything ELSE the process printed) for check_m4 alone."""
    argv, env = _m4_call(tmp_path, **kw)
    proc = subprocess.run(argv, capture_output=True, text=True, env=env, cwd=str(_REPO), timeout=60)
    lines = proc.stdout.splitlines(keepends=True)
    rows = [ln.rstrip("\n").split("\t", 2) for ln in lines if ln.startswith("ROW\t")]
    assert len(rows) == 1, (proc.stdout, proc.stderr)
    _, status, detail = rows[0]
    rest = "".join(ln for ln in lines if not ln.startswith("ROW\t"))
    return status, detail, rest + proc.stderr


# ── the known state ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("baseline", ["market", "forward"])
def test_no_production_model_is_fail_not_an_infrastructure_skip(tmp_path, baseline):
    status, detail, _ = _m4(tmp_path, baseline=baseline, stderr=NO_PROD + "\n", rc=1)
    assert status == "FAIL"
    assert detail == (
        f"no MLB model in production (baseline={baseline}; check_mlb_live_secondary: "
        f"'{NO_PROD}') — M4 needs the NEXT gate-passing promotion to PASS its live "
        "check; once one exists, run with M4_BASELINE=forward (ADR-025 §4 forward gate)"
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


def test_the_message_among_other_stderr_lines_is_still_fail(tmp_path):
    """A warning or traceback line before or after it does not hide the exact line."""
    err = (
        "UserWarning: pandas only supports SQLAlchemy connectable\n"
        f"{NO_PROD}\n"
        "Traceback (most recent call last):\n"
    )
    status, _, _ = _m4(tmp_path, stderr=err, rc=1)
    assert status == "FAIL"


# ── the command sent ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("baseline", "argv", "shown"),
    [
        (None, MARKET_ARGV, "market"),
        ("market", MARKET_ARGV, "market"),
        ("forward", FORWARD_ARGV, "forward"),
    ],
    ids=["unset-is-market", "market", "forward"],
)
def test_the_exact_command_per_baseline(tmp_path, baseline, argv, shown):
    """The env-sourcing link keeps its own 2>/dev/null. The script's stderr goes to a
    remote temp file, printed after its stdout and tagged. The argv is the runbook §1
    invocation (market) or the ADR-025 §4 forward gate."""
    status, detail, _ = _m4(tmp_path, baseline=baseline, stdout="  VERDICT: PASS\n")
    assert status == "PASS"
    assert detail.startswith(f"live-secondary VERDICT: PASS (baseline={shown})")
    repo = tmp_path / "repo"
    (sent,) = (tmp_path / "ssh_cmd.log").read_text().splitlines()
    assert sent == (
        "set -a; . /etc/sibyl/env 2>/dev/null; set +a; "
        "trap 'rm -f \"$e\"' EXIT HUP INT TERM; e=$(mktemp) || exit 1; "
        f'(cd {repo} && .venv/bin/python {argv}) 2>"$e"; '
        'sed \'s/^/STDERR: /\' "$e"; rm -f "$e"'
    )
    assert (tmp_path / "py_argv.log").read_text() == argv + "\n"


def test_an_unknown_baseline_sends_nothing(tmp_path):
    status, detail, _ = _m4(tmp_path, baseline="Market")
    assert (status, detail) == ("SKIP", "unknown M4_BASELINE='Market' (market|forward)")
    assert not (tmp_path / "ssh_cmd.log").exists()


# ── the remote stderr file never outlives the run ───────────────────────────────

DSN_TRACEBACK = (
    "Traceback (most recent call last):\n"
    f"psycopg2.OperationalError: connection to postgresql://sibyl:{SECRET}@db failed\n"
)


@pytest.mark.parametrize(
    "fake",
    [{"stdout": "  VERDICT: PASS\n"}, {"stderr": DSN_TRACEBACK, "rc": 1}],
    ids=["normal-run", "non-zero-exit"],
)
def test_the_stderr_file_is_removed_after_the_run(tmp_path, fake):
    """The file holds the script's stderr, and a DB traceback can print its DSN. The
    remote side's temp directory is empty afterwards (controls: the plain rm alone
    passes these)."""
    remote_tmp = tmp_path / "remote_tmp"
    remote_tmp.mkdir()
    _m4(tmp_path, mktemp_dir=remote_tmp, **fake)
    (made,) = (tmp_path / "mktemp.log").read_text().splitlines()
    assert Path(made).parent == remote_tmp, "the remote side made its file here"
    assert list(remote_tmp.iterdir()) == []


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("shell", ["zsh", "dash", "bash"])
def test_the_stderr_file_is_removed_when_the_remote_shell_is_terminated(tmp_path, shell, sig):
    """A hung-up ssh signals the remote shell, and the plain rm at the end never runs.
    Signal the remote shell (TERM, or HUP as a hang-up sends) while the script is
    mid-run, after it wrote its stderr: the trap still removes the file.

    Under each shell ssh may run the command with. gmk's remote user logs in to zsh
    (``getent passwd``, 2026-09-25T17:55:04Z). Measured (sibyl-0c, 17:55Z): with an
    EXIT-only trap, zsh and dash both LEAVE the file on SIGTERM and bash removes it, so
    the TERM in the trap is what cleans up on gmk."""
    import shutil
    import signal
    import time

    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is not installed here")
    remote_tmp = tmp_path / "remote_tmp"
    remote_tmp.mkdir()
    argv, env = _m4_call(
        tmp_path, mktemp_dir=remote_tmp, remote_shell=shell, stderr=DSN_TRACEBACK, rc=1, sleep=2
    )
    proc = subprocess.Popen(argv, env=env, cwd=str(_REPO), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)  # fmt: skip
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        files = list(remote_tmp.iterdir())
        if (tmp_path / "ssh.pid").exists() and files and files[0].read_text() == DSN_TRACEBACK:
            break
        time.sleep(0.05)
    else:
        proc.kill()
        pytest.fail("the remote side never wrote its stderr file")
    os.kill(int((tmp_path / "ssh.pid").read_text()), getattr(signal, sig))
    proc.communicate(timeout=30)
    assert list(remote_tmp.iterdir()) == []


# ── several VERDICT lines: the last one on stdout is the verdict ────────────────


@pytest.mark.parametrize(
    "verdicts",
    [("FAIL", "PASS"), ("PASS", "FAIL"), ("FAIL", "PASS", "FAIL"), ("PASS", "FAIL", "PASS")],
)
def test_the_last_stdout_verdict_wins(tmp_path, verdicts):
    """The LAST line, not the first nor the second: three lines kill `head -1` and
    `sed -n '1,2p' | tail -1` alike (round 3, OpenAI)."""
    out = "".join(f"  VERDICT: {v}\n" for v in verdicts)
    status, detail, _ = _m4(tmp_path, stdout=out)
    assert status == verdicts[-1]
    assert detail.startswith(f"live-secondary VERDICT: {verdicts[-1]} (baseline=market)")


@pytest.mark.parametrize("indent", ["", "  ", "\t", " \t "], ids=["none", "spaces", "tab", "mixed"])
def test_any_leading_whitespace_before_verdict_parses(tmp_path, indent):
    """The contract is [[:space:]]*, not spaces only (round 3, Kimi): a TAB-indented FAIL
    is a FAIL, not an unparsed SKIP."""
    status, _, _ = _m4(tmp_path, stdout=f"{indent}VERDICT: FAIL\n")
    assert status == "FAIL"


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
    ("line", "channel"),
    [
        ("no production model in registry for domain=nhl", "stderr"),
        ("no production model in registry for domain=mlb (retrying)", "stderr"),
        ("WARNING: no production model in registry for domain=mlb", "stderr"),
        ("NO PRODUCTION MODEL IN REGISTRY FOR DOMAIN=MLB", "stderr"),
        (NO_PROD, "stdout"),
    ],
    ids=["other-domain", "trailing-text", "leading-text", "uppercase", "on-stdout"],
)
def test_a_near_miss_message_stays_skip(tmp_path, line, channel):
    """Only the exact full line, on the script's STDERR, is the known state. Anything
    else is an unknown one."""
    status, detail, _ = _m4(tmp_path, **{channel: line + "\n"}, rc=1)
    assert status == "SKIP" and "(ssh/env/DB?)" in detail


# ── VERDICT comes from stdout only ──────────────────────────────────────────────


def test_a_stderr_verdict_line_is_no_verdict(tmp_path):
    status, detail, _ = _m4(tmp_path, stderr="VERDICT: PASS\n", rc=1)
    assert status == "SKIP" and "(ssh/env/DB?)" in detail


def test_a_late_stderr_verdict_cannot_override_stdouts(tmp_path):
    """Stderr prints after stdout, so under a plain 2>&1 the stderr line was the LAST
    VERDICT line and won."""
    status, detail, _ = _m4(tmp_path, stdout="  VERDICT: FAIL\n", stderr="VERDICT: PASS\n")
    assert status == "FAIL"
    assert detail.startswith("live-secondary VERDICT: FAIL (baseline=market)")


@pytest.mark.parametrize("channel", ["stdout", "stderr"])
def test_an_unrecognized_verdict_is_never_shown(tmp_path, channel):
    """The unrecognized text can be anything, including a secret. The reason records
    its length only."""
    verdict = f"token={SECRET}"
    status, detail, printed = _m4(tmp_path, report=True, **{channel: f"VERDICT: {verdict}\n"})
    assert status == "SKIP"
    assert SECRET not in detail and SECRET not in printed
    if channel == "stdout":
        assert detail == (
            f"unrecognized live-secondary verdict ({len(verdict)} chars, not shown) — "
            "cannot map to a gate state"
        )


# ── check_m4 prints nothing of its own ─────────────────────────────────────────


@pytest.mark.parametrize(
    "fake",
    [
        {"stderr": NO_PROD + "\n", "rc": 1},
        {"stdout": "  VERDICT: PASS\n", "stderr": "some warning\n"},
        {"stderr": "NO PRODUCTION MODEL IN REGISTRY FOR DOMAIN=MLB\n", "rc": 1},
        {"ssh_down": True},
    ],
    ids=["no-production", "verdict", "near-miss", "ssh-down"],
)
def test_check_m4_prints_nothing(tmp_path, fake):
    """The remote output is only PARSED: nothing of it, and nothing of ssh's own
    stderr, reaches the terminal. The row is the only output."""
    _, _, printed = _m4(tmp_path, **fake)
    assert printed == ""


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
    assert SECRET not in printed, "the script's stderr is parsed, never echoed"
