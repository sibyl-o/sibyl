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
GOOD_METADATA = {"metrics": {"rank_ic": 0.15, "basis": _BASIS}, "n_features": 97}
V7_METADATA = {"metrics": {"rank_ic": 0.139, "basis": _BASIS}, "n_features": 97}
#: The pre-ADR-028 shape: a bare IC with no statement of how it was measured.
UNLABELLED_V7_METADATA = {"metrics": {"rank_ic": 0.139}, "n_features": 97}


def _make_sibyl_stub(path: Path, *, write_metadata: bool) -> None:
    """A fake ``sibyl`` that, on ``train equities --output DIR …``, writes
    ``DIR/metadata.json`` (or, when ``write_metadata`` is false, writes
    nothing — simulating a trainer that exits 0 but produces no model)."""
    body = '#!/usr/bin/env bash\nout=""\n'
    body += (
        'while [ $# -gt 0 ]; do case "$1" in --output) out="$2"; shift 2;; *) shift;; esac; done\n'
    )
    if write_metadata:
        meta = json.dumps(GOOD_METADATA)
        body += 'mkdir -p "$out"\n'
        body += f"cat > \"$out/metadata.json\" <<'META'\n{meta}\nMETA\n"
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

    log_dir = tmp_path / "logs"
    return {"repo": repo, "log_dir": log_dir, "venv_bin": venv_bin}


def _run(sandbox: dict[str, object]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["SIBYL_REPO_DIR"] = str(sandbox["repo"])
    env["SIBYL_RETRAIN_LOG_DIR"] = str(sandbox["log_dir"])
    env.pop("SLACK_WEBHOOK_URL", None)  # keep Phase 5 quiet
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
    falls through to no-promote and still exits 0 — training succeeded."""
    (Path(str(sandbox["repo"])) / "models" / "equities_v7" / "metadata.json").unlink()
    result = _run(sandbox)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "vs-v7 comparison failed; keeping v7" in result.stdout
    assert "not promoting" in result.stdout


def test_no_metadata_produced_fails_the_unit(sandbox):
    """Guard the other direction: a genuine training failure (trainer exits 0
    but produces no model) must STILL fail the unit — we only made the
    *post-training* bookkeeping non-fatal, not training itself."""
    _make_sibyl_stub(Path(str(sandbox["venv_bin"])) / "sibyl", write_metadata=False)
    result = _run(sandbox)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "no metadata.json produced" in result.stdout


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
    assert "WARN: vs-v7 comparison failed" in src
    assert "WARN: registry.json candidate write failed" in src
    # The decision/summary greps can't abort under pipefail on no-match.
    assert 'DECISION=$(grep "PROMOTION_DECISION=" "$LOG" | tail -1 | cut -d= -f2 || true)' in src
    assert "| tail -10 || true)" in src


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
