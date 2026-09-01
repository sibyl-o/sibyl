"""The re-derivation job must fail when it cannot verify.

`SHARP_BOUND_MEASURED` was stale for three days at 0.176673 against a true
0.221116 — a 25% error in a pre-registered bound — because nothing compared the
recorded number to the computed one. `scripts/rsi_a8_recompute.py` closed that,
then ran only when someone remembered.

The workflow that automates it has exactly one way to be worthless: skipping
when the corpus is missing. A verification that passes because it could not
verify reports green for the same reason it reports nothing. These tests pin the
two properties that prevent that — the job runs where the corpus actually is,
and every non-zero exit from the script propagates.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

_REPO = Path(__file__).resolve().parents[3]
_WF = _REPO / ".github/workflows/measured-constants.yml"
_SCRIPT = _REPO / "scripts/rsi_a8_recompute.py"


def _wf() -> dict:
    return yaml.safe_load(_WF.read_text())


def _run_step() -> str:
    for step in _wf()["jobs"]["rederive"]["steps"]:
        if "rsi_a8_recompute" in str(step.get("run", "")):
            return step["run"]
    raise AssertionError("no step invokes the re-derivation")


class TestItRunsWhereTheCorpusIs:
    def test_the_job_is_self_hosted(self) -> None:
        """The opposite of the census, and for the opposite reason.

        The corpus is gitignored and ~11 MB, so it is absent from a
        GitHub-hosted runner but present on the runner host. "It cannot run in
        CI" was true only of the hosted lane.
        """
        assert _wf()["jobs"]["rederive"]["runs-on"] == "self-hosted"

    def test_it_points_at_the_corpus_outside_the_checkout(self) -> None:
        """The runner checks out to _work/, where the gitignored corpus is not."""
        step = _run_step()
        assert "$CORPUS" in step or "${CORPUS}" in step
        env = next(
            s["env"]
            for s in _wf()["jobs"]["rederive"]["steps"]
            if "env" in s and "CORPUS" in s["env"]
        )
        corpus = env["CORPUS"]
        assert corpus.startswith("/"), "must be absolute — the checkout does not contain it"
        assert corpus.endswith("corpus_sealed.jsonl")


class TestItCannotPassWithoutVerifying:
    def test_the_scripts_exit_code_propagates(self) -> None:
        """No `|| true`, no `continue-on-error`, and an explicit final exit."""
        step = _run_step()
        assert "|| true" not in step
        assert re.search(r"^\s*exit \"?\$\{?rc\}?\"?", step, re.MULTILINE), (
            "the job must exit with the script's own code"
        )
        job = _wf()["jobs"]["rederive"]
        assert job.get("continue-on-error") is not True
        for s in job["steps"]:
            assert s.get("continue-on-error") is not True

    def test_a_missing_corpus_is_a_failure_not_a_skip(self) -> None:
        """EXIT_NO_CORPUS (2) must be an error, never swallowed.

        This is the single property that decides whether the job is worth
        having: on this lane the corpus is supposed to exist, so its absence is
        a finding about the host, not a reason to say nothing.
        """
        step = _run_step()
        assert "::error::NO CORPUS" in step
        # And no branch may turn a non-zero code into success.
        assert not re.search(r"\b2\)\s*(echo[^\n]*)?exit 0", step)

    def test_every_documented_exit_code_is_handled(self) -> None:
        """A code the workflow does not name would print nothing useful."""
        src = _SCRIPT.read_text()
        codes = set()
        for m in re.finditer(r"EXIT_[A-Z_]+,?\s*(?:EXIT_[A-Z_]+,?\s*)*=\s*([0-9,\s]+)", src):
            codes.update(int(x) for x in re.findall(r"\d+", m.group(1)))
        assert codes, "could not read the script's exit vocabulary"
        step = _run_step()
        unhandled = [c for c in sorted(codes) if not re.search(rf"^\s*{c}\)", step, re.MULTILINE)]
        assert not unhandled, f"workflow does not name exit code(s) {unhandled}"
