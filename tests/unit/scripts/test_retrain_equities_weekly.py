"""Unit tests for ``scripts/retrain_equities_weekly.sh`` (the script that
``sibyl-retrain-equities.service`` runs).

The load-bearing property — and the one OPS #1789 is about — is the
**failure model**: training is the only fatal phase. Once ``sibyl train``
has produced a ``metadata.json``, every downstream bookkeeping step
(vs-v7 comparison, the ``registry.json`` candidate write, the Slack
summary) is best-effort and must NOT flip the oneshot to ``failed``.

This is the #938 incident class: the dropped Phase-4 ``auto_commit`` exited
128 *after* a successful train+promote, turning a green retrain into a unit
failure that ticketed the service-failure digest. #938 removed that one step
but added no test and left the same ``set -e``-aborts-after-success shape in
the other post-training steps (notably the ``registry.json`` write, which on
gmk reads a gitignored/regenerated file per ADR-011). These tests pin the
generalized fix: a successful train exits 0 even when the bookkeeping breaks,
while a genuine training failure (no metadata) still fails the unit.

We drive the real bash script with a stubbed ``sibyl`` binary (mirrors
``test_retrain_sports_weekly.py``); ``SIBYL_REPO_DIR`` / ``SIBYL_RETRAIN_LOG_DIR``
keep it hermetic.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "retrain_equities_weekly.sh"

# rank_ic that clears the >=0.95 ratio gate vs the v7 baseline -> PROMOTE.
#
# Both fixtures carry a matching `basis` because ADR-028 made that a PRECONDITION of
# comparing at all: the gate now refuses a ratio whose two sides were measured
# differently, which is what let v7's 0.139 (minted on ~115-name pseudo-cross-
# sections) stand as an unclearable bar for four months. A fixture without a basis
# is now a REJECT, and `test_gate_refuses_when_the_basis_is_absent` pins that.
_BASIS = "shared_calendar_cross_section"
#: The rest of the split-geometry fingerprint the gate compares beside `val_years`,
#: in its check order: the weekly recipe's test window, training window, label
#: horizon and sampling stride (stamped top-level by `_save_artifacts` from its
#: config today), and the split algorithm, window mode and effective purge embargo
#: (stamped by the sibling window-purge PR #2564, NOT at this base — so a candidate
#: carrying them models the trainer after that PR lands).
SPLIT_GEOMETRY = {
    "test_months": 12,
    "train_years": 2,
    "target_horizon_days": 252,
    "split_algorithm": "val_cal_purge_v1",
    "sample_frequency_days": 5,
    "expanding_window": False,
    "purge_embargo_days_effective": 353,
}
#: The recipe bar's spelling of the same fingerprint.
BAR_SPLIT_GEOMETRY = {f"gate_bar_{k}": v for k, v in SPLIT_GEOMETRY.items()}
#: Every candidate records a rank-IC IR and its validation geometry, as `sibyl train`
#: does (the evaluator writes `rank_ic_ir`; `_save_artifacts` stamps top-level
#: `val_years` from `--val-years`): the gate compares both since 2026-10-14, and
#: the full split-geometry fingerprint since 2026-10-15.
GOOD_METADATA = {
    "metrics": {"rank_ic": 0.15, "rank_ic_ir": 2.0, "basis": _BASIS},
    "val_years": 3,
    **SPLIT_GEOMETRY,
    "n_features": 97,
}
#: SHIPPED SHAPE, deliberately. This fixture carried only `rank_ic` + `basis`, so the
#: end-to-end run exercised the FALLBACK branch and the whole `gate_bar_rank_ic` path
#: could have been deleted with this suite still green — four panel legs said so
#: independently, and the integration test is the one that caught the two previous
#: sightings of this anti-pattern. It now mirrors production: bar, bar IR, bar-basis,
#: and the artifact numbers (and the artifact's own top-level `val_years`) that must
#: NOT be gated on — PLUS the fields production does not record yet,
#: `gate_bar_val_years` and the `gate_bar_*` split fingerprint. Without them every
#: candidate is REJECTed on geometry (that is `SHIPPED_V7_METADATA` below), so the
#: PROMOTE paths this file pins need a labelled bar; the labels are hypothetical
#: until the recipe is re-measured under this unit's geometry.
V7_METADATA = {
    "metrics": {
        "rank_ic": 0.0474,
        "rank_ic_ir": 1.3309,
        "basis": _BASIS,
        "gate_bar_rank_ic": 0.0563,
        "gate_bar_rank_ic_ir": 1.88,
        "gate_bar_basis": _BASIS,
        "gate_bar_val_years": 3,
        **BAR_SPLIT_GEOMETRY,
    },
    "val_years": 1,
    "n_features": 97,
}
#: The incumbent EXACTLY as the repo (and gmk, 2026-10-14) ships it: no bar geometry.
SHIPPED_V7_METADATA = json.loads((REPO_ROOT / "models/equities_v7/metadata.json").read_text())
#: The pre-ADR-028 shape: a bare IC with no statement of how it was measured.
UNLABELLED_V7_METADATA = {"metrics": {"rank_ic": 0.139}, "n_features": 97}
#: Clears the ARTIFACT (0.0474) but not the RECIPE bar (0.0563). The whole point of
#: the split, driven through the shell rather than asserted on `decide` directly.
BEATS_ARTIFACT_NOT_RECIPE_METADATA = {
    "metrics": {"rank_ic": 0.0500, "rank_ic_ir": 2.0, "basis": _BASIS},
    "val_years": 3,
    **SPLIT_GEOMETRY,
    "n_features": 97,
}
#: The 2026-10-12 challenger (`models/challengers/equities_v7_vy3` on gmk), its
#: gate-relevant fields verbatim: the v7 recipe at `--val-years 3`. The IC-only gate
#: printed PROMOTE for it at 98.70%; its IR is 0.9353 against the bar's 1.88. Its
#: geometry, re-read on gmk 2026-10-15T06:46:37Z: test_months 12, train_years 2,
#: target_horizon_days 252, and NO `split_algorithm`; at 07:27:45Z:
#: sample_frequency_days 5, and NO `expanding_window` or
#: `purge_embargo_days_effective`.
VY3_METADATA = {
    "metrics": {
        "rank_ic": 0.05557,
        "rank_ic_std": 0.059414,
        "rank_ic_ir": 0.9353,
        "basis": _BASIS,
        "artifact_trained_on_basis": _BASIS,
        "artifact_scored_on_basis": _BASIS,
    },
    "val_years": 3,
    "test_months": 12,
    "train_years": 2,
    "target_horizon_days": 252,
    "sample_frequency_days": 5,
    "n_features": 60,
}
#: The same challenger as the trainer will stamp it once the window-purge PR lands.
VY3_STAMPED_METADATA = {
    **VY3_METADATA,
    "split_algorithm": "val_cal_purge_v1",
    "expanding_window": False,
    "purge_embargo_days_effective": 353,
}


#: Opens each recorded `sibyl` call in `sibyl.argv`. Not a string any argv carries.
_ARGV_SEP = "---- sibyl call ----"


def _sibyl_calls(sandbox: dict[str, object]) -> list[list[str]]:
    """Every `sibyl` invocation the script made, in order, each as its argv list."""
    lines = (Path(str(sandbox["venv_bin"])) / "sibyl.argv").read_text().splitlines()
    calls: list[list[str]] = []
    for line in lines:
        if line == _ARGV_SEP:
            calls.append([])
        else:
            assert calls, f"argv recorded before any separator: {lines!r}"
            calls[-1].append(line)
    return calls


#: Opens each recorded `curl` call in `curl.argv` — the script's Slack channel. Calls
#: are NUL-delimited because the Phase-5 summary's `--data` spans several lines.
_CURL_SEP = "---- curl call ----"
#: The webhook a test arms. `curl` is stubbed, so nothing is ever sent anywhere.
_WEBHOOK = "https://hooks.example.invalid/retrain-equities-test"


def _curl_calls(sandbox: dict[str, object]) -> list[list[str]]:
    """Every `curl` invocation the script made, in order, each as its argv list."""
    record = Path(str(sandbox["stub_bin"])) / "curl.argv"
    if not record.exists():
        return []
    fields = record.read_text().split("\0")
    assert fields[-1] == "", f"unterminated curl record: {fields!r}"
    calls: list[list[str]] = []
    for field in fields[:-1]:
        if field == _CURL_SEP:
            calls.append([])
        else:
            assert calls, f"curl argv recorded before any separator: {fields!r}"
            calls[-1].append(field)
    return calls


def _alert_payloads(sandbox: dict[str, object]) -> list[str]:
    """The `--data` of every curl call that went to the armed webhook."""
    payloads = []
    for call in _curl_calls(sandbox):
        assert call[-1] == _WEBHOOK, f"a curl call did not target the webhook: {call!r}"
        payloads.append(call[call.index("--data") + 1])
    return payloads


def _make_sibyl_stub(
    path: Path, *, write_metadata: bool, candidate: dict | None = None, exit_code: int = 0
) -> None:
    """A fake ``sibyl`` that, on ``train equities --output DIR …``, writes
    ``DIR/metadata.json`` (or, when ``write_metadata`` is false, writes
    nothing — simulating a trainer that exits 0 but produces no model).

    ``candidate`` overrides what that metadata says, so a test can drive a specific
    IC through the REAL shell wrapper rather than asserting on ``decide`` directly.

    ``exit_code`` non-zero makes it fail the way the real CLI does: print
    ``Training failed: …`` and ``raise typer.Exit(1)`` (cli/training.py). That is
    what 4 of 4 Saturdays 2026-09-19..10-10 did, on PurgeInfeasibleError.
    """
    body = '#!/usr/bin/env bash\nout=""\n'
    # Record the exact argv of EVERY call, one arg per line, each call opened by a
    # separator line, APPENDED beside the stub (read by `_sibyl_calls`). Appending,
    # because `>` kept only the LAST call: a later `sibyl` invocation in the script
    # would overwrite the train call's argv and the flags test would read the wrong one.
    body += f'printf "%s\\n" "{_ARGV_SEP}" "$@" >> "$(dirname "$0")/sibyl.argv"\n'
    body += (
        'while [ $# -gt 0 ]; do case "$1" in --output) out="$2"; shift 2;; *) shift;; esac; done\n'
    )
    if write_metadata:
        meta = json.dumps(candidate if candidate is not None else GOOD_METADATA)
        body += 'mkdir -p "$out"\n'
        body += f"cat > \"$out/metadata.json\" <<'META'\n{meta}\nMETA\n"
    if exit_code:
        body += 'echo "Training failed: val_cal->test purge is INFEASIBLE under this split"\n'
        body += f"exit {exit_code}\n"
    path.write_text(body)
    path.chmod(0o755)


@pytest.fixture
def sandbox(tmp_path: Path) -> dict[str, object]:
    """A hermetic repo layout: stubbed ``.venv/bin/{sibyl,python}``, a v7
    baseline metadata, and a separate log dir. The registry is created
    per-test so we can exercise both the present and absent paths."""
    repo = tmp_path / "repo"
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (repo / "models" / "equities_v7").mkdir(parents=True)
    (repo / "models" / "equities_v7" / "metadata.json").write_text(json.dumps(V7_METADATA))

    _make_sibyl_stub(venv_bin / "sibyl", write_metadata=True)
    # The script's Phase-2 heredoc imports `sibyl.autopilot.equities_gate` (the
    # promotion decision lives there so it can be unit-tested — ADR-028). In
    # PRODUCTION `$PY_BIN` is the real venv interpreter, which can import the
    # package. A bare symlink here could NOT: Python resolves sys.prefix from the
    # symlink's own location, so it would treat the empty sandbox `.venv` as its
    # root and find no site-packages. Wrap instead, so the sandbox has the same
    # import capability production does.
    shim = venv_bin / "python"
    shim.write_text(
        f'#!/usr/bin/env bash\nexec env PYTHONPATH="{REPO_ROOT / "src"}" "{sys.executable}" "$@"\n'
    )
    shim.chmod(0o755)

    # A recording `curl`, put on PATH only by `_run(..., slack=True)`. The script
    # calls `curl` by bare name, so this is the channel its alerts actually use.
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    curl = stub_bin / "curl"
    curl.write_text(
        f'#!/usr/bin/env bash\nprintf \'%s\\0\' "{_CURL_SEP}" "$@" >> "$(dirname "$0")/curl.argv"\n'
    )
    curl.chmod(0o755)

    log_dir = tmp_path / "logs"
    return {"repo": repo, "log_dir": log_dir, "venv_bin": venv_bin, "stub_bin": stub_bin}


def _run(sandbox: dict[str, object], *, slack: bool = False) -> subprocess.CompletedProcess[str]:
    """Run the real script. ``slack`` arms SLACK_WEBHOOK_URL (as /etc/sibyl/env does
    on gmk) with the recording `curl` first on PATH; otherwise Phase 5 stays quiet."""
    env = os.environ.copy()
    env["SIBYL_REPO_DIR"] = str(sandbox["repo"])
    env["SIBYL_RETRAIN_LOG_DIR"] = str(sandbox["log_dir"])
    env.pop("SLACK_WEBHOOK_URL", None)  # keep Phase 5 quiet
    if slack:
        env["SLACK_WEBHOOK_URL"] = _WEBHOOK
        env["PATH"] = f"{sandbox['stub_bin']}{os.pathsep}{env['PATH']}"
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _registry_path(sandbox: dict[str, object]) -> Path:
    return Path(str(sandbox["repo"])) / "models" / "registry.json"


def _new_model_dir(sandbox: dict[str, object]) -> Path:
    date = datetime.now(UTC).strftime("%Y%m%d")
    return Path(str(sandbox["repo"])) / "models" / f"equities_v9_{date}"


def test_promote_with_registry_present_exits_zero_and_writes_candidate(sandbox):
    """Happy path: train succeeds, IC clears the gate, registry present ->
    exit 0 and the v9 candidate is registered."""
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (_new_model_dir(sandbox) / "metadata.json").is_file()
    registry = json.loads(_registry_path(sandbox).read_text())
    assert any("equities_v9_" in k for k in registry), registry
    assert "as candidate" in result.stdout


def test_promote_with_registry_absent_still_exits_zero(sandbox):
    """The OPS #1789 / #938 incident class: a successful, *promoted* train
    whose registry bookkeeping fails (registry.json absent — exactly gmk's
    gitignored/regenerated state per ADR-011) must NOT fail the unit."""
    assert not _registry_path(sandbox).exists()
    result = _run(sandbox)
    assert result.returncode == 0, result.stdout + result.stderr
    # The model still trained; only the best-effort registry write was skipped.
    assert (_new_model_dir(sandbox) / "metadata.json").is_file()
    assert "registry.json candidate write failed (non-fatal" in result.stdout


def test_comparison_failure_keeps_v7_and_exits_zero(sandbox):
    """If the vs-v7 comparison can't run (prod metadata missing), the retrain
    falls through to no-promote and still exits 0 — training succeeded.

    Stronger than it used to be. The old inline heredoc raised on the missing file
    and printed NO decision line, leaving DECISION empty and relying on the
    downstream `else` branch. Going through `equities_gate.main` means an
    unreadable side produces an EXPLICIT REJECT — a refusal is a real answer, and
    an absent one reads exactly like a considered one.
    """
    (Path(str(sandbox["repo"])) / "models" / "equities_v7" / "metadata.json").unlink()
    result = _run(sandbox)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "could not read metadata" in result.stdout
    assert "PROMOTION_DECISION=REJECT" in result.stdout
    assert "not promoting" in result.stdout


def test_no_metadata_produced_fails_the_unit(sandbox):
    """Guard the other direction: a genuine training failure (trainer exits 0
    but produces no model) must STILL fail the unit — we only made the
    *post-training* bookkeeping non-fatal, not training itself."""
    _make_sibyl_stub(Path(str(sandbox["venv_bin"])) / "sibyl", write_metadata=False)
    result = _run(sandbox)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "no metadata.json produced" in result.stdout


def _log_text(sandbox: dict[str, object]) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    return (Path(str(sandbox["log_dir"])) / f"retrain-equities-{stamp}.log").read_text()


@pytest.mark.parametrize("train_rc", [1, 3])
def test_a_failed_train_reaches_the_FAIL_branch_alerts_and_fails_the_unit(sandbox, train_rc):
    """The 2026-09-19..10-10 incident. `sibyl train` exited 1 on PurgeInfeasibleError
    four Saturdays running, and 0 of the 4 logs held a "[retrain] FAIL" line: under
    `set -euo pipefail` the failed `sibyl train | tee` pipeline aborted the script
    BEFORE the FAIL/Slack branch, so the unit failed and nobody was told.

    The failure must reach that branch: a FAIL line naming the trainer's own exit
    status (3 as well as 1, so the status is read, not assumed), exactly one alert on
    the channel the script already uses, nothing past training, and exit 1.
    """
    _make_sibyl_stub(
        Path(str(sandbox["venv_bin"])) / "sibyl", write_metadata=False, exit_code=train_rc
    )
    result = _run(sandbox, slack=True)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"[retrain] FAIL: sibyl train exited {train_rc}" in result.stdout, result.stdout
    assert f"[retrain] FAIL: sibyl train exited {train_rc}" in _log_text(sandbox)
    alerts = _alert_payloads(sandbox)
    assert len(alerts) == 1, alerts
    assert "Sibyl retrain FAILED" in alerts[0]
    assert f"sibyl train exited {train_rc}" in alerts[0]
    assert "PROMOTION_DECISION" not in result.stdout


def test_an_unwritable_log_never_swallows_the_alert(sandbox):
    """#2560 round 1 (DeepSeek): the FAIL branch's `echo | tee -a "$LOG"` runs under
    `set -euo pipefail`. If the log cannot be appended to by then (disk full, a
    permission change), `tee` still copies to stdout but exits 1, and `set -e` aborted
    the branch BEFORE its Slack call: the one moment an alert matters most. The stub
    trainer makes the log read-only and then fails, the way a filling disk would mid-run
    (the outer `tee` already holds its descriptor, so only a fresh open fails)."""
    stub = Path(str(sandbox["venv_bin"])) / "sibyl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'chmod 444 "$SIBYL_RETRAIN_LOG_DIR"/*.log\n'
        'echo "Training failed: disk full" >&2\n'
        "exit 1\n"
    )
    stub.chmod(0o755)
    result = _run(sandbox, slack=True)

    assert result.returncode == 1, result.stdout + result.stderr
    alerts = _alert_payloads(sandbox)
    assert len(alerts) == 1, (alerts, result.stdout, result.stderr)
    assert "sibyl train exited 1" in alerts[0]


def test_a_train_that_fails_AFTER_writing_metadata_is_still_a_failure(sandbox):
    """A trainer that wrote metadata.json and THEN exited non-zero failed. Before the
    fix `set -e` killed the unit here (silently); falling through on the metadata
    check alone would instead compare and register a partial artifact. Neither: the
    FAIL branch runs, alerts, and the candidate is never compared or registered.
    This is also the case that tells the TRAINER's status from `tee`'s."""
    _make_sibyl_stub(Path(str(sandbox["venv_bin"])) / "sibyl", write_metadata=True, exit_code=1)
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox, slack=True)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "[retrain] FAIL: sibyl train exited 1" in result.stdout, result.stdout
    alerts = _alert_payloads(sandbox)
    assert len(alerts) == 1, alerts
    assert "sibyl train exited 1" in alerts[0]
    assert "PROMOTION_DECISION" not in result.stdout
    assert json.loads(_registry_path(sandbox).read_text()) == {}, "a failed train was registered"


def test_a_train_with_no_model_still_alerts(sandbox):
    """The branch that WAS reachable (trainer exits 0, no metadata.json) keeps its
    alert and its exit 1 — the fix routes a second cause into it, not around it."""
    _make_sibyl_stub(Path(str(sandbox["venv_bin"])) / "sibyl", write_metadata=False)
    result = _run(sandbox, slack=True)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "[retrain] FAIL: no metadata.json produced" in result.stdout
    alerts = _alert_payloads(sandbox)
    assert len(alerts) == 1, alerts
    assert "Sibyl retrain FAILED" in alerts[0]
    assert "no metadata" in alerts[0]


def test_a_successful_train_sends_only_the_summary_never_a_FAIL_alert(sandbox):
    """The success path is unchanged: exit 0, no FAIL line, and the webhook gets
    exactly one post, the Phase-5 summary."""
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox, slack=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "[retrain] FAIL" not in result.stdout
    assert "PROMOTION_DECISION=PROMOTE" in result.stdout
    alerts = _alert_payloads(sandbox)
    assert len(alerts) == 1, alerts
    assert "Sibyl weekly equities retrain" in alerts[0]
    assert "FAILED" not in alerts[0]


def test_script_never_commits_or_pushes(sandbox):
    """Regression lock for #938: this script must not git-commit/push model
    artifacts (the exit-128 prod->main divergence ADR-011 ended). A future
    refactor that reintroduces auto_commit/push is caught here. We check the
    code body only — the comments deliberately *explain* the removed
    auto_commit, so banning the bare word would forbid documenting it."""
    code = "\n".join(
        ln for ln in SCRIPT.read_text().splitlines() if not ln.lstrip().startswith("#")
    )
    for forbidden in ("auto_commit", "git push", "git commit", "git add"):
        assert forbidden not in code, f"{forbidden!r} reappeared in the script body"


def test_post_training_bookkeeping_is_guarded(sandbox):
    """Belt-and-suspenders: the three post-training steps stay non-fatal. If a
    future edit drops a guard, a broken bookkeeping step could once again fail
    a green retrain (the OPS #1789 incident class)."""
    src = SCRIPT.read_text()
    # vs-v7 comparison and registry write fall through to a WARN.
    assert "WARN: vs-v7 comparison exited non-zero" in src
    assert "WARN: registry.json candidate write failed" in src
    # The decision/summary greps can't abort under pipefail on no-match.
    assert (
        'DECISION=$(grep "PROMOTION_DECISION=" "$DECISION_FILE" 2>/dev/null '
        "| tail -1 | cut -d= -f2 || true)" in src
    )
    assert "| tail -10 || true)" in src
    # And the decision must NOT be read back out of the accumulated per-day log:
    # a second run on the same day would inherit the previous run's verdict.
    assert 'grep "PROMOTION_DECISION=" "$LOG"' not in src, (
        "the decision is being read from the append-only log again — a same-day "
        "re-run can inherit a stale PROMOTE (see test_a_stale_decision_...)"
    )


def test_script_is_executable():
    """Systemd ExecStart needs +x; easy to lose on a ``git restore``."""
    assert os.access(SCRIPT, os.X_OK), f"{SCRIPT} must be executable"


def test_gate_refuses_when_the_basis_is_absent(sandbox):
    """End-to-end: an incumbent with no declared basis must NOT be promoted against.

    This is the historical shape — v7's metadata carried a bare `rank_ic` with no
    statement of how it was measured, and the gate divided by it anyway. Even with a
    candidate that clears the ratio (0.15 vs 0.139 = 108%), an unlabelled incumbent
    now yields REJECT, because a ratio across two unknown measurements is not
    evidence (ADR-028).
    """
    (Path(str(sandbox["repo"])) / "models" / "equities_v7" / "metadata.json").write_text(
        json.dumps(UNLABELLED_V7_METADATA)
    )
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "basis missing" in result.stdout
    assert "PROMOTION_DECISION=REJECT" in result.stdout
    # and nothing was registered
    assert json.loads(_registry_path(sandbox).read_text()) == {}


def test_the_header_does_not_restate_the_gate_bar_as_a_number():
    """A gate bar written into prose is a second source of truth that cannot be
    rebaselined — and this file carried one for four months.

    Its header read "Rank IC must be within 95% of current production v7 (IC=0.139).
    If new IC < 0.132, keep v7". ADR-028 invalidated 0.139 (measured on ~115-name
    pseudo-cross-sections while the model ranks ~439) and moved the bar to
    `metrics.gate_bar_rank_ic`. The comment did not move, so a reader auditing the
    gate would have been told the wrong bar BY THE FILE THAT IMPLEMENTS IT.

    Third sighting of the same anti-pattern (ADR-024 NFL, ADR-025 MLB/NHL, ADR-028
    equities), so it gets a structural guard rather than a promise: the header may
    say where the bar LIVES, never what it IS.
    """
    header = "\n".join(
        line for line in SCRIPT.read_text().splitlines() if line.lstrip().startswith("#")
    )
    stale = re.findall(r"IC\s*[=<>]+\s*0\.\d+", header)
    assert not stale, (
        f"the header states a gate-bar VALUE: {stale}. Name the SOURCE "
        "(metrics.gate_bar_rank_ic) instead — a number here cannot be rebaselined."
    )


def test_the_recipe_bar_governs_END_TO_END_not_just_in_the_unit_test(sandbox):
    """Drive a candidate that beats the ARTIFACT but not the RECIPE through the shell.

    Four panel legs made the same point: the sandbox fixture carried no
    `gate_bar_rank_ic`, so this integration suite exercised only the fallback branch
    and the entire recipe-gate could have been deleted with everything still green.
    The integration test is the one that caught the two previous sightings of this
    anti-pattern, so it has to be the one that pins the new behaviour.

    Candidate 0.0500 clears the deployed artifact (0.0474 -> 105%) and misses the
    recipe bar (0.0563 -> 89%). REJECT is the correct answer, and it must come out of
    the real script, not out of `decide` called directly.
    """
    _make_sibyl_stub(
        Path(str(sandbox["venv_bin"])) / "sibyl",
        write_metadata=True,
        candidate=BEATS_ARTIFACT_NOT_RECIPE_METADATA,
    )
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROMOTION_DECISION=REJECT" in result.stdout
    assert "prod_ic=0.0563" in result.stdout, (
        "the shell compared against the ARTIFACT (0.0474), not the RECIPE bar — "
        f"got: {result.stdout}"
    )
    assert json.loads(_registry_path(sandbox).read_text()) == {}


def test_a_candidate_that_beats_the_recipe_bar_is_registered_END_TO_END(sandbox):
    """The mirror. Without a PROMOTE path through the shell, a typo in the decision
    plumbing (`= "PROMOTEE"`, a renamed grep variable) passes every other test."""
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)  # GOOD_METADATA: rank_ic 0.15 vs bar 0.0563

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROMOTION_DECISION=PROMOTE" in result.stdout
    assert "prod_ic=0.0563" in result.stdout
    assert json.loads(_registry_path(sandbox).read_text()) != {}, (
        "a promoted candidate was not registered — the decision never reached Phase 3"
    )


def test_a_stale_decision_from_an_earlier_run_cannot_be_reused(sandbox):
    """The log is a TRANSCRIPT, not a return value.

    `DECISION=$(grep PROMOTION_DECISION= "$LOG" | tail -1)` read a per-DAY,
    append-only log. A second run on the same day whose comparison emits NOTHING
    inherits the PREVIOUS run's verdict — and a prior PROMOTE registers a model that
    was never compared. Two panel legs found this independently.

    THE FIXTURE HAS TO SILENCE PHASE 2, and that is the whole subtlety. My first
    version seeded a stale PROMOTE and let this run emit a REJECT — but the REJECT is
    appended AFTER the seeded line, so `tail -1` picks it up and the test passed even
    with the bug restored. The mutation harness caught it: a guard that cannot fail is
    not a guard. The hole only opens when this run produces no decision at all (a
    missing interpreter, a broken PYTHONPATH, an OOM kill), so the stub below exits
    silently and non-zero.
    """
    log_dir = Path(str(sandbox["log_dir"]))
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    (log_dir / f"retrain-equities-{stamp}.log").write_text(
        "[retrain] an earlier run today, which PROMOTED\nPROMOTION_DECISION=PROMOTE\n"
    )

    # Phase 2 and Phase 3 both use $PY_BIN; training uses $SIBYL_BIN and is unaffected.
    broken = Path(str(sandbox["venv_bin"])) / "python"
    broken.write_text("#!/usr/bin/env bash\nexit 1\n")
    broken.chmod(0o755)

    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "not promoting" in result.stdout, (
        "a silent Phase 2 inherited the earlier run's PROMOTE from the shared "
        f"per-day log instead of falling through to no-promote: {result.stdout}"
    )
    assert "[retrain] decision: PROMOTE" not in result.stdout


def test_the_weekly_train_runs_with_three_validation_years(sandbox):
    """The default validation window cannot be purged at --horizon 252 (the unit failed
    2026-10-10), and four years leaves no training set on gmk's data; 3 trains."""
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)
    assert result.returncode == 0, result.stdout + result.stderr
    # The TRAIN call's argv, picked out of every recorded call — not whichever
    # `sibyl` invocation happened to run last.
    train_calls = [c for c in _sibyl_calls(sandbox) if c[:2] == ["train", "equities"]]
    assert len(train_calls) == 1, _sibyl_calls(sandbox)
    argv = train_calls[0]
    assert argv[argv.index("--val-years") + 1] == "3"
    for flag, value in (("--horizon", "252"), ("--ranker", "lambdarank")):
        assert argv[argv.index(flag) + 1] == value
    assert "--boruta" in argv


def test_the_vy3_candidate_is_REJECTED_on_IR_END_TO_END(sandbox):
    """The 2026-10-12 incident through the real script, against a labelled bar.

    With the geometry matching (bar labelled val_years 3 and the split fingerprint,
    candidate trained under the same, `split_algorithm` stamped as the window-purge
    PR will), the IC ratio alone clears (98.70%) and the IR ratio does not
    (49.75%). The IC-only gate printed PROMOTE here; nothing may be registered.
    """
    _make_sibyl_stub(
        Path(str(sandbox["venv_bin"])) / "sibyl",
        write_metadata=True,
        candidate=VY3_STAMPED_METADATA,
    )
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROMOTION_DECISION=REJECT" in result.stdout
    assert "PROMOTION_DECISION=PROMOTE" not in result.stdout
    assert "split_algorithm=val_cal_purge_v1" in result.stdout, "the fingerprint matched"
    assert "ratio=98.70%" in result.stdout, "precondition: the IC ratio alone clears"
    assert "ir_ratio=49.75%" in result.stdout
    assert "below 95% of the bar on: rank_ic_ir" in result.stdout
    assert "not promoting" in result.stdout
    assert json.loads(_registry_path(sandbox).read_text()) == {}, "a REJECT was registered"


def test_against_the_SHIPPED_bar_the_vy3_candidate_is_REJECTED_on_geometry(sandbox):
    """What sibyl-retrain-equities.service does on Saturday after this change.

    The incumbent is the repo's own `models/equities_v7/metadata.json`, unmodified:
    it records no `gate_bar_val_years`, so the comparison is refused before any
    ratio is formed — and the reason names the remedy.
    """
    (Path(str(sandbox["repo"])) / "models" / "equities_v7" / "metadata.json").write_text(
        json.dumps(SHIPPED_V7_METADATA)
    )
    _make_sibyl_stub(
        Path(str(sandbox["venv_bin"])) / "sibyl", write_metadata=True, candidate=VY3_METADATA
    )
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROMOTION_DECISION=REJECT" in result.stdout
    assert "the bar records no validation geometry" in result.stdout
    assert "record gate_bar_val_years" in result.stdout
    assert "[retrain] decision: REJECT" in result.stdout
    assert json.loads(_registry_path(sandbox).read_text()) == {}, "a REJECT was registered"


def test_the_REAL_vy3_artifact_is_REJECTED_on_the_split_fingerprint_END_TO_END(sandbox):
    """Against a fully labelled bar, the artifact as `sibyl train` writes it at this
    base — no `split_algorithm` — is refused naming the field, through the shell.

    Fail-closed until the window-purge PR stamps the field; nothing is registered.
    """
    _make_sibyl_stub(
        Path(str(sandbox["venv_bin"])) / "sibyl", write_metadata=True, candidate=VY3_METADATA
    )
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROMOTION_DECISION=REJECT" in result.stdout
    assert "the candidate records no split_algorithm" in result.stdout
    assert "ratio=" not in result.stdout, "it must refuse BEFORE dividing"
    assert "[retrain] decision: REJECT" in result.stdout
    assert json.loads(_registry_path(sandbox).read_text()) == {}, "a REJECT was registered"


@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("test_months", 6),
        ("train_years", 3),
        ("target_horizon_days", 126),
        ("split_algorithm", "window_purge_v1"),
        ("sample_frequency_days", 7),
        ("expanding_window", True),
        ("purge_embargo_days_effective", 370),
    ],
)
def test_a_candidate_on_another_split_geometry_is_REJECTED_END_TO_END(sandbox, field, other):
    """A candidate that clears both ratios by far (GOOD_METADATA: IC 0.15, IR 2.0)
    but was fit under a different test window, training window, horizon, split,
    sampling stride, window mode or embargo than the bar was measured under is
    refused — the gate used to see only `val_years`, and before #2562's fold-1 not
    the stride (the panel's wrong PROMOTE: stride 7 against a bar measured at 5),
    the window mode or the embargo."""
    _make_sibyl_stub(
        Path(str(sandbox["venv_bin"])) / "sibyl",
        write_metadata=True,
        candidate={**GOOD_METADATA, field: other},
    )
    _registry_path(sandbox).write_text("{}")
    result = _run(sandbox)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROMOTION_DECISION=REJECT" in result.stdout
    assert "SPLIT GEOMETRY MISMATCH" in result.stdout
    assert f"candidate {field}={other!r}" in result.stdout
    assert json.loads(_registry_path(sandbox).read_text()) == {}, "a REJECT was registered"
