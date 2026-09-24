"""Tests for the statusCheckRollup gate in scripts/safe-merge.sh (#1865).

Behavioral contract:
 1. The rollup can hold SEVERAL entries under ONE check name. When a branch is
    force-pushed during review the workflow's own `cancel-in-progress`
    concurrency group kills the in-flight run, leaving a COMPLETED/CANCELLED row
    that the re-run's SUCCESS row never replaces. Only the LATEST entry per name
    describes the branch's current state — the gate must dedupe on name and read
    that one. Measured on PR #1861 (2026-08-16): `gh pr checks --required` said
    every required check was SUCCESS and branch protection accepted the merge,
    while safe-merge refused forever on the superseded CANCELLED row. Terminal
    state ⇒ waiting never clears it, and the printed remedy was --force, which
    disables ALL gating rather than ignoring one stale row.
 2. Dedup keeps the latest, NOT the greenest: SUCCESS-then-FAILURE on one name
    must still block. (The mirror of case 1 — it is what proves the fix was not
    written as "prefer the passing row".)
 3. CANCELLED is reported as its own verdict, distinct from `fail`. A cancelled
    run is not evidence of a broken test, and labelling it "fail" is what made
    the #1861 diagnosis slow. It is still not GREEN, so it still blocks.
 4. StatusContext entries (the non-CheckRun rollup variant — external statuses)
    carry `context`/`state`/`createdAt` and no `startedAt`/`conclusion`. They
    must normalise and dedupe without crashing the jq program.

These drive the SHIPPED jq program through `--gate-only`, a stdin-fed debug seam
that runs the real normalise → dedupe → classify path and exits with the gate's
verdict (0 = would merge, 1 = would refuse) without touching gh. A Python
re-implementation of the normalisation would pass while the shell stayed broken.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "safe-merge.sh"

# The exact check name that blocked PR #1861.
_NAME = "test (non-domains, tests/unit --ignore=tests/unit/domains)"


def _check_run(
    name: str,
    conclusion: str | None,
    started: str,
    completed: str | None = None,
    status: str = "COMPLETED",
    workflow: str = "CI",
) -> dict:
    """A CheckRun rollup entry, shaped exactly as `gh pr view --json statusCheckRollup` emits it."""
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "startedAt": started,
        "completedAt": completed,
        "detailsUrl": "https://github.com/sibyl-o/sibyl/actions/runs/1/job/1",
        "workflowName": workflow,
    }


def _status_context(context: str, state: str, created: str) -> dict:
    """A StatusContext rollup entry — no startedAt/completedAt/conclusion fields at all."""
    return {
        "__typename": "StatusContext",
        "context": context,
        "state": state,
        "targetUrl": "https://example.invalid/status",
        "createdAt": created,
    }


def _gate(entries: list[dict]) -> tuple[int, dict[str, str], str]:
    """Run the real gate over `entries`; return (exit code, {name: verdict}, combined output)."""
    env = dict(os.environ)
    # A developer's exported advisory list would silently turn a fixture advisory.
    env.pop("SIBYL_SAFE_MERGE_ADVISORY", None)
    proc = subprocess.run(
        ["bash", str(_SCRIPT), "--gate-only"],
        input=json.dumps(entries),
        capture_output=True,
        text=True,
        env=env,
    )
    verdicts: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "\t" in line:
            verdict, name = line.split("\t", 1)
            verdicts[name] = verdict
    return proc.returncode, verdicts, proc.stdout + proc.stderr


class TestSupersededEntries:
    def test_cancelled_then_success_merges(self):
        """#1865: the force-push-cancelled row must not outvote the re-run that passed."""
        rc, verdicts, out = _gate(
            [
                # Verbatim timestamps from PR #1861.
                _check_run(_NAME, "CANCELLED", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z"),
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:36:02Z", "2026-08-16T19:00:10Z"),
            ]
        )
        assert verdicts == {_NAME: "pass"}, out
        assert rc == 0, out

    def test_one_line_per_name_regardless_of_rollup_order(self):
        """Dedup keys on the timestamp, not on input order — the newest row can arrive first."""
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:36:02Z", "2026-08-16T19:00:10Z"),
                _check_run(_NAME, "CANCELLED", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z"),
            ]
        )
        assert verdicts == {_NAME: "pass"}, out
        assert rc == 0, out

    def test_success_then_failure_blocks(self):
        """The mirror of #1865: dedup keeps the LATEST entry, not the greenest one."""
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z"),
                _check_run(_NAME, "FAILURE", "2026-08-16T18:36:02Z", "2026-08-16T19:00:10Z"),
            ]
        )
        assert verdicts == {_NAME: "fail"}, out
        assert rc == 1, out
        assert _NAME in out

    def test_latest_cancelled_still_blocks(self):
        """A cancelled LATEST run is not green — no evidence either way, so it blocks."""
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z"),
                _check_run(_NAME, "CANCELLED", "2026-08-16T18:36:02Z", "2026-08-16T19:00:10Z"),
            ]
        )
        assert verdicts == {_NAME: "cancelled"}, out
        assert rc == 1, out

    def test_cancelled_is_not_labelled_fail(self):
        """Reported distinctly: 'fail' on a cancelled run is what made #1861 slow to diagnose."""
        _rc, verdicts, out = _gate(
            [_check_run(_NAME, "CANCELLED", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z")]
        )
        assert verdicts == {_NAME: "cancelled"}, out
        assert "fail" not in out

    def test_resolved_cancellation_does_not_mask_a_second_red_check(self):
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, "CANCELLED", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z"),
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:36:02Z", "2026-08-16T19:00:10Z"),
                _check_run("mypy", "FAILURE", "2026-08-16T18:36:02Z", "2026-08-16T18:40:00Z"),
            ]
        )
        assert verdicts == {_NAME: "pass", "mypy": "fail"}, out
        assert rc == 1, out


class TestGateNotWeakened:
    def test_single_failure_blocks(self):
        rc, verdicts, out = _gate(
            [_check_run("mypy", "FAILURE", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z")]
        )
        assert verdicts == {"mypy": "fail"}, out
        assert rc == 1, out

    def test_in_progress_run_is_pending_and_blocks(self):
        """An unfinished run has no conclusion — it must not read as a pass."""
        rc, verdicts, out = _gate(
            [_check_run("mypy", None, "2026-08-16T18:22:07Z", None, status="IN_PROGRESS")]
        )
        assert verdicts == {"mypy": "pending"}, out
        assert rc == 1, out

    def test_all_green_merges(self):
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:36:02Z", "2026-08-16T19:00:10Z"),
                _check_run("mypy", "SKIPPED", "2026-08-16T18:36:02Z", "2026-08-16T18:36:30Z"),
            ]
        )
        assert verdicts == {_NAME: "pass", "mypy": "pass"}, out
        assert rc == 0, out


class TestStatusContextVariant:
    def test_status_context_normalises(self):
        """The non-CheckRun variant has no startedAt/conclusion — it must not crash the jq."""
        rc, verdicts, out = _gate([_status_context("vercel", "SUCCESS", "2026-08-16T18:22:07Z")])
        assert verdicts == {"vercel": "pass"}, out
        assert rc == 0, out

    def test_failing_status_context_blocks(self):
        rc, verdicts, out = _gate([_status_context("vercel", "FAILURE", "2026-08-16T18:22:07Z")])
        assert verdicts == {"vercel": "fail"}, out
        assert rc == 1, out
        assert "vercel" in out

    def test_status_context_dedupes_on_created_at(self):
        """NEWEST ROW FIRST, deliberately.

        With the older FAILURE listed first, jq's stable sort reproduces the
        right answer from ARRAY ORDER alone, so the test passes even if the
        ordering key is destroyed — verified: mutating `ts` to `""` left all 13
        tests green. `gh` makes no promise about array order, so the fixture
        must be hostile to it or this leg of the dedup is unpinned.
        """
        rc, verdicts, out = _gate(
            [
                _status_context("vercel", "SUCCESS", "2026-08-16T18:36:02Z"),
                _status_context("vercel", "FAILURE", "2026-08-16T18:22:07Z"),
            ]
        )
        assert verdicts == {"vercel": "pass"}, out
        assert rc == 0, out

    def test_status_context_newest_FAILURE_blocks_even_when_listed_first(self):
        """The mirror: dedup keeps the LATEST, not the GREENEST.

        Without this, the ordering key can be reduced to array order and the
        gate MERGES PAST A RED required check while the suite stays green —
        which is strictly worse than the #1865 bug it replaces.
        """
        rc, verdicts, out = _gate(
            [
                _status_context("vercel", "FAILURE", "2026-08-16T19:00:00Z"),
                _status_context("vercel", "SUCCESS", "2026-08-16T18:22:07Z"),
            ]
        )
        assert verdicts == {"vercel": "fail"}, out
        assert rc == 1, out

    def test_an_unrecognised_state_maps_to_fail_and_blocks(self):
        """An unmodelled StatusContext state must block, not fall through.

        NOTE ON WHAT THIS DOES *NOT* COVER, so the next reader is not misled:
        it pins the jq's `else "fail"` mapping, NOT the classify `case`'s `*`
        arm. The jq emits only pass/fail/cancelled/pending, so `*` is
        unreachable by construction and no fixture can reach it — verified by
        mutation: swapping `*)` for `fail|cancelled|pending)` leaves the whole
        suite green because the two are behaviourally identical today.

        That is why `*` is the SOLE non-pass arm rather than one alternative
        beside an enumeration: a future verdict word then blocks structurally,
        with no test required to notice it was forgotten. Safety by
        construction, where a test could only ever confirm it after the fact.
        """
        rc, verdicts, out = _gate([_status_context("vercel", "ERROR", "2026-08-16T19:00:00Z")])
        assert verdicts == {"vercel": "fail"}, out
        assert rc == 1, out

    def test_mixed_variants_dedupe_independently(self):
        rc, verdicts, out = _gate(
            [
                _status_context("vercel", "PENDING", "2026-08-16T18:36:02Z"),
                _check_run(_NAME, "CANCELLED", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z"),
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:36:02Z", "2026-08-16T19:00:10Z"),
            ]
        )
        assert verdicts == {_NAME: "pass", "vercel": "pending"}, out
        assert rc == 1, out


# ── Panel-review findings on PR #1866 (2026-08-16), each reproduced first ────


class TestFalsePassPaths:
    """Three ways "keep the latest" could still pass a PR whose real state is red.

    Every one was demonstrated against the real gate via `--gate-only` before
    being fixed, so these are regression pins, not speculation.
    """

    def test_a_queued_rerun_beside_a_stale_success_does_not_pass(self):
        """An unorderable entry (empty ts) sorts BEFORE every ISO timestamp, so
        the stale green won the group and the gate exited 0 while a re-run was
        still queued. A check that has not started cannot be resolved to pass."""
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z"),
                _check_run(_NAME, None, "", None, status="QUEUED"),
            ]
        )
        assert verdicts == {_NAME: "pending"}, out
        assert rc == 1, out

    def test_a_pending_row_wins_its_group_regardless_of_order(self):
        """Same property with the pending row listed FIRST — it must not depend
        on array order in either direction."""
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, None, "", None, status="IN_PROGRESS"),
                _check_run(_NAME, "SUCCESS", "2026-08-16T18:22:07Z", "2026-08-16T18:35:14Z"),
            ]
        )
        assert verdicts == {_NAME: "pending"}, out
        assert rc == 1, out

    def test_a_timestamp_TIE_breaks_toward_not_pass(self):
        """`startedAt` is the workflow-RUN start at 1s granularity, so every job
        in one workflow shares a timestamp — a tie is the NORMAL case, not an
        edge case. Untied, it degrades to `gh` array order."""
        tie = "2026-08-16T19:42:35Z"
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, "CANCELLED", tie, "2026-08-16T19:50:00Z"),
                _check_run(_NAME, "SUCCESS", tie, "2026-08-16T19:55:00Z"),
            ]
        )
        assert verdicts == {_NAME: "cancelled"}, out
        assert rc == 1, out

    def test_a_tie_with_the_failure_listed_last_also_blocks(self):
        """The mirror, so the tiebreak cannot be satisfied by array order."""
        tie = "2026-08-16T19:42:35Z"
        rc, verdicts, out = _gate(
            [
                _check_run(_NAME, "SUCCESS", tie, "2026-08-16T19:55:00Z"),
                _check_run(_NAME, "FAILURE", tie, "2026-08-16T19:50:00Z"),
            ]
        )
        assert verdicts == {_NAME: "fail"}, out
        assert rc == 1, out

    def test_the_same_check_name_in_two_workflows_does_not_mask(self):
        """A FAILURE `lint` in Test masked by a SUCCESS `lint` in CI. Latent —
        no collision exists today — but `.name` alone merges them, and the
        payload already carries `workflowName`."""
        rc, verdicts, out = _gate(
            [
                _check_run("lint", "SUCCESS", "2026-08-16T19:00:00Z", None, workflow="CI"),
                _check_run("lint", "FAILURE", "2026-08-16T18:00:00Z", None, workflow="Test"),
            ]
        )
        assert rc == 1, out
        assert "fail" in out


class TestMergeMethodDefault:
    """`--squash` must survive the caller passing OTHER gh args.

    The default used to apply only when `PASSTHROUGH` was empty. The one caller
    who cannot leave it empty is the one this repo's own guard creates: the
    action predicate REFUSES a merge that carries no `--match-head-commit <sha>`,
    so pinning a merge to its reviewed head is mandatory. Passing the pin made
    PASSTHROUGH non-empty, the default vanished, `gh pr merge` got no merge
    method — and printed its help AND EXITED 0, so the failure read as "the merge
    ran and said nothing". Three attempts on PR #2313 looked like flag-syntax
    mistakes before the script was read.

    These drive the SHIPPED script with a `gh` stub on PATH and assert on the
    argv it actually receives. Asserting on the script's own echo line would pass
    while the exec'd command stayed wrong.
    """

    @staticmethod
    def _gh_stub(tmp_path):
        """A `gh` that serves a green rollup and records the merge argv."""
        argv_log = tmp_path / "merge_argv.txt"
        stub = tmp_path / "gh"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "pr" && "$2" == "view" ]]; then\n'
            '  echo \'[{"__typename":"CheckRun","name":"ci","status":"COMPLETED",'
            '"conclusion":"SUCCESS","startedAt":"2026-01-01T00:00:00Z",'
            '"completedAt":"2026-01-01T00:01:00Z","workflowName":"CI"}]\'\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "pr" && "$2" == "merge" ]]; then\n'
            f'  printf "%s\\n" "$@" > {argv_log}\n'
            "  exit 0\n"
            "fi\n"
            "exit 9\n"
        )
        stub.chmod(0o755)
        return stub, argv_log

    def _run(self, tmp_path, extra: list[str]):
        _stub, argv_log = self._gh_stub(tmp_path)
        env = dict(os.environ)
        env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"
        proc = subprocess.run(
            ["bash", str(_SCRIPT), "4242", *extra],
            capture_output=True,
            text=True,
            env=env,
        )
        return proc, argv_log

    def _merge_argv(self, tmp_path, extra: list[str]) -> list[str]:
        proc, argv_log = self._run(tmp_path, extra)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        # One argv element per line (the stub writes `printf "%s\n" "$@"`).
        # `.split()` would re-split an element that carries a space, which is
        # exactly the corruption test_an_arg_with_a_space_stays_one_arg pins.
        return argv_log.read_text().splitlines()

    # Every assertion below is on the EXACT argv. Membership (`"--squash" in
    # argv`) let four mutations survive round 1: a doubled `--squash --squash`,
    # an appended instead of prepended default, and two methods at once all
    # contain "--squash". gh does not care where --squash sits; the exact list
    # is simply the cheapest assertion that also catches drops and duplicates.
    _PR = ["pr", "merge", "4242"]
    _SHA = "0" * 40

    def test_a_head_pin_does_not_eat_the_squash_default(self, tmp_path):
        # The exact shape the action predicate demands, and the one that broke.
        argv = self._merge_argv(tmp_path, ["--", "--match-head-commit", self._SHA])
        assert argv == [*self._PR, "--squash", "--match-head-commit", self._SHA], (
            "pinning a merge to its reviewed head must not silently drop the "
            f"merge method — gh received {argv!r}"
        )

    def test_no_gh_args_still_squashes(self, tmp_path):
        # The case that always worked; kept so a fix that inverts the condition
        # cannot pass on the new case alone.
        assert self._merge_argv(tmp_path, []) == [*self._PR, "--squash"]

    @pytest.mark.parametrize(
        "method",
        # Every spelling gh parses as a method. Each is its own case because
        # each is its own literal in the scan; round 1 parametrised only
        # --merge/--rebase, and deleting -s|-m|-r or --squash survived.
        # Round 2 added the `=`-attached TRUE spellings: only `--merge=true` was
        # tested, so dropping `--rebase=*` or `--squash=*`, or narrowing `=*` to
        # `=true` (which would miss `=1`/`=T`), survived.
        [
            "--merge",
            "--rebase",
            "--squash",
            "-m",
            "-r",
            "-s",
            "--merge=true",
            "--rebase=true",
            "--squash=true",
            "--merge=1",
            "--rebase=T",
            # one per remaining spelling in `_truthy` (strconv.ParseBool's set)
            "--merge=t",
            "--squash=TRUE",
            "--rebase=True",
            "-m=true",
            "-dm",
            "-dr=1",
        ],
    )
    def test_an_explicit_method_is_not_overridden(self, tmp_path, method):
        # The other direction: naming a method must SUPPRESS the default, or the
        # fix would hand gh two merge methods (or `--squash --squash`).
        argv = self._merge_argv(tmp_path, ["--", method])
        assert argv == [*self._PR, method], f"named {method}, got {argv!r}"

    def test_a_method_after_the_head_pin_is_still_seen(self, tmp_path):
        # A scan that stopped at the first token (or ate one token too many
        # after the pin's value) would prepend --squash beside --merge.
        extra = ["--match-head-commit", self._SHA, "--merge"]
        assert self._merge_argv(tmp_path, ["--", *extra]) == [*self._PR, *extra]

    @pytest.mark.parametrize(
        "extra",
        [
            # A value that LOOKS like a method, once per value-taking flag gh
            # lists — each is its own literal in the scan, so dropping any one
            # fails its own case.
            ["-t", "-m"],
            ["--subject", "-m"],
            ["-b", "-s"],
            ["--body", "--squash"],
            ["-F", "-r"],
            ["--body-file", "--rebase"],
            ["-A", "-m"],
            ["--author-email", "--merge"],
            ["-R", "-s"],
            ["--repo", "-r"],
            ["--match-head-commit", "-m"],
            # An attached short value: in `-tm`, "m" is the subject text.
            ["-tm"],
            # A long bool flag must not be read as a cluster of short letters:
            # `--admin` spelled out contains an "m".
            ["--admin"],
        ],
        ids=lambda e: " ".join(e),
    )
    def test_a_method_shaped_value_does_not_suppress_the_default(self, tmp_path, extra):
        # `-t -m`: -m is the SUBJECT TEXT to gh, so gh sees no method — the
        # help-and-exit-0 failure this class exists for, reached through a value.
        argv = self._merge_argv(tmp_path, ["--", *extra])
        assert argv == [*self._PR, "--squash", *extra], argv

    @pytest.mark.parametrize(
        "extra", [["-t", "-m", "-r"], ["-tm", "-r"], ["--delete-branch", "-m"]]
    )
    def test_the_scan_resumes_after_a_value_or_a_bool(self, tmp_path, extra):
        # The controls for the case above: a separate value consumes EXACTLY one
        # token (-r after it is a real method), an ATTACHED value (`-tm`)
        # consumes none, and a bool flag consumes none (-m after
        # --delete-branch is a real method, though the spelled-out name contains
        # a "t"). Without these, a scan that detected nothing at all would pass
        # every method-shaped-value case.
        assert self._merge_argv(tmp_path, ["--", *extra]) == [*self._PR, *extra]

    # ── round 2 (2026-09-24): a method flag is a BOOL, and `--` ends parsing ──

    @pytest.mark.parametrize(
        "extra",
        [
            ["--merge=false"],
            ["--rebase=0"],
            ["-m=false"],
            ["-r=F"],
            ["--merge=nonsense"],  # not a pflag true: gh will refuse it loudly
            ["--merge", "--merge=false"],  # the LAST occurrence wins
            # ...across spellings of ONE flag: -m and --merge are the same bool.
            # Without these, mapping `m` or `r` to the wrong method survived.
            ["-m", "--merge=false"],
            ["-r", "--rebase=0"],
            ["--", "--merge"],  # after a second `--`, --merge is a positional
            ["--subject=-m"],  # an `=`-attached value is the whole value
            # Round 3 (2026-09-24) named survivors. ParseBool's false set is
            # 0 f F false FALSE False, and only `false`, `0`, `F`, `f` were tested,
            # so adding `FALSE` to the true set survived.
            ["--merge=FALSE"],
            ["--rebase=False"],
            # NOT false to gh: outside both ParseBool sets, so gh exits with
            # `invalid argument`. The wrapper cannot reject them itself without a
            # third state; what it must not do is read one as a method. Adding any
            # of these to `_truthy` must fail here, not only `y` (round 1 on #2324).
            ["--merge=y"],
            ["--merge=yes"],
            ["--rebase=Y"],
            ["--merge=on"],
            ["--rebase=2"],
        ],
        ids=lambda e: " ".join(e),
    )
    def test_a_method_that_gh_reads_as_off_keeps_the_default(self, tmp_path, extra):
        # Each of these names a method TOKEN that gh's parser does not turn on;
        # before round 2 every one suppressed --squash and gh got no method.
        assert self._merge_argv(tmp_path, ["--", *extra]) == [*self._PR, "--squash", *extra]

    @pytest.mark.parametrize(
        "extra",
        [
            ["--merge=false", "--merge"],  # last wins, the other way round
            ["--merge", "--", "stray"],  # a method BEFORE the second `--` counts
            ["--subject=-m", "-r"],  # an attached value consumes no next token
            ["-t=-m", "-r"],
            ["--squash=false", "--merge"],  # squash off is fine when merge is on
            # One method OFF must not switch a DIFFERENT method off: each method
            # has its own state. Without these, writing merge's (or rebase's)
            # value into the other's slot survived the sweep.
            ["--merge", "--rebase=false"],
            ["--rebase", "--merge=false"],
            # Round 3 named survivors. `_val=true` is set before each letter is
            # read. Hoisted above the ARGUMENT loop it is set once, so `-s=0 -m`
            # hands the stale "0" to the next argument's -m; no case put an
            # `=`-valued short flag before a bare one in a LATER argument. (Hoisted
            # only above the per-letter loop it is an equivalent mutant: an `=`
            # value always ends its cluster, so no later letter can see it.)
            ["-s=0", "-m"],
            ["-m=0", "-s"],
            # A method slot that could be switched off but not back on survived for
            # squash; merge had `--merge=false --merge` above, rebase had nothing.
            ["--squash=false", "--squash"],
            ["--rebase=false", "--rebase"],
        ],
        ids=lambda e: " ".join(e),
    )
    def test_a_method_gh_reads_as_on_is_not_overridden(self, tmp_path, extra):
        assert self._merge_argv(tmp_path, ["--", *extra]) == [*self._PR, *extra]

    @pytest.mark.parametrize("extra", [["--squash=false"], ["-s=0"], ["--squash", "-s=f"]])
    def test_squash_switched_off_with_no_other_method_is_refused(self, tmp_path, extra):
        # Prepending --squash cannot help: the caller's later `=false` wins. The
        # only honest outcome is a loud refusal before gh is called at all.
        proc, argv_log = self._run(tmp_path, ["--", *extra])
        assert proc.returncode == 2, proc.stdout + proc.stderr
        assert "no other merge method is on" in proc.stderr
        assert not argv_log.exists(), "gh pr merge must not run"

    def test_an_arg_with_a_space_stays_one_arg(self, tmp_path):
        # Two legs said the `${a[@]+"${a[@]}"}` rebuild word-splits and globs.
        # Measured on bash 3.2.57 and 5.3: it does neither. This pins it.
        extra = ["--match-head-commit", self._SHA, "--subject", "My PR title", "--body", "*"]
        argv = self._merge_argv(tmp_path, ["--", *extra])
        assert argv == [*self._PR, "--squash", *extra], argv
