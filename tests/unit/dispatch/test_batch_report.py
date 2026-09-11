"""``sibyl dispatch batch-report`` — the daily batch, offline.

A scripted gh runner (the ``automerge.GhRunner`` shape, extended from
``test_draft_sweep._FakeGh``) drives every gh path; the verdict truth table
is exhaustive; the CLI is driven through Typer's runner including ``--post``
against a fake transport. The invariant under test throughout: the tool
computes a verdict and never issues ``gh pr merge`` / ``ready`` / ``comment``.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from sibyl.dispatch import batch_report as br
from sibyl.dispatch.automerge import NEEDS_HUMAN, SAFE
from sibyl.dispatch.batch_report import (
    AUTODEV_HEAD_PREFIX,
    AUTODEV_LABEL,
    CI_GREEN,
    CI_INDETERMINATE,
    CI_NONE,
    CI_PENDING,
    CI_RED,
    CI_UNKNOWN,
    PANEL_ABSENT,
    PANEL_INCONSISTENT,
    PANEL_POSTED,
    PANEL_STALE,
    PANEL_UNKNOWN,
    PANEL_UNTRUSTED,
    PR_LIST_LIMIT,
    REASON_LIST_TRUNCATED,
    VERDICT_HOLD,
    VERDICT_MERGE,
    PRComment,
    build_report,
    ci_state,
    decide,
    is_autodev_pr,
    panel_state,
    parse_panel_record,
    parse_review_marker,
    post_report,
    record_authors,
    render_markdown,
    render_text,
    tasks_by_pr_number,
)
from sibyl.dispatch.reconcile import Check

NOW = datetime(2026, 9, 10, 13, 0, tzinfo=UTC)
HEAD = "0123456789abcdef0123456789abcdef01234567"
OTHER_HEAD = "fedcba9876543210fedcba9876543210fedcba98"
# The authenticated gh account `record_authors` falls back to, and therefore
# the only login whose panel record counts unless the env names others.
OWNER = "raold"
TRUSTED = frozenset({OWNER})
_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


@functools.cache
def _predicates():
    """The merge-predicate hook module — the OTHER reader of the panel-author
    allowlist.

    It is a hook script, not a package module, so it has to be loaded by path.
    Loaded through ``spec_from_file_location`` rather than the
    ``sys.path.insert`` that ``tests/unit/scripts/test_action_predicates.py``
    uses: that call is never reverted, so it leaves ``scripts/`` on the import
    path for the rest of the session and every later ``import`` of a
    same-named module resolves to it. Panel round 1 (4 of 6 legs) — a second
    site doing it is not made correct by the first one existing.
    """
    name = "_claude_action_predicates"
    cached = sys.modules.get(name)
    if cached is not None:  # another test already imported it — reuse, never replace
        return cached
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before exec: the module defines dataclasses, and `dataclasses`
    # resolves annotations through `sys.modules[cls.__module__]`. This is the
    # one thing a plain import does that we still need; the `sys.path` mutation
    # is the part we are avoiding.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _record(sha: str = HEAD, *, verdict: str = "MERGEABLE") -> str:
    """A #2169-contract panel record comment body."""
    return f"Panel round 1 folded.\n\nPANEL-VERDICT: {verdict} head={sha}\n"


def _c(body: str, author: str = OWNER) -> PRComment:
    return PRComment(author=author, body=body)


def _cs(bodies: list[str], author: str = OWNER) -> list[PRComment]:
    return [_c(b, author) for b in bodies]


def _marker(**over: str) -> str:
    fields = {
        "v": "2",
        "status": "posted",
        "verdict": "approve",
        "consistent": "1",
        "sha": HEAD[:12],
        "provider": "claude",
        "critical": "0",
        "high": "0",
        "medium": "0",
        "low": "1",
    }
    fields.update(over)
    body = " ".join(f"{k}={v}" for k, v in fields.items())
    return f"## 🤖 Automated pre-review\n\nNO_FINDINGS\n\n---\n<!-- review: {body} -->\n"


def _pr(
    number: int,
    *,
    head: str | None = None,
    labels: list[str] | None = None,
    created: str = "2026-09-10T10:00:00Z",
    updated: str | None = None,
    title: str = "dispatch 45: sync README",
    sha: str = HEAD,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "headRefName": head if head is not None else f"{AUTODEV_HEAD_PREFIX}{number}-2026-09-10",
        "url": f"https://github.com/sibyl-o/sibyl/pull/{number}",
        "createdAt": created,
        "updatedAt": updated if updated is not None else created,
        "headRefOid": sha,
        "labels": [{"name": lbl} for lbl in (labels or [])],
    }


GREEN = [{"name": "lint", "bucket": "pass"}, {"name": "test", "bucket": "pass"}]
RED = [{"name": "lint", "bucket": "pass"}, {"name": "test", "bucket": "fail"}]


class _FakeGh:
    """Scripted gh runner; records every call so tests can assert NO merge."""

    def __init__(
        self,
        list_payload: list[dict[str, Any]] | None,
        *,
        files_by_pr: dict[int, list[str] | None] | None = None,
        checks_by_pr: dict[int, list[dict[str, Any]] | None] | None = None,
        comments_by_pr: dict[int, list[str] | list[tuple[str, str]] | None] | None = None,
        login: str | None = OWNER,
    ) -> None:
        self.list_payload = list_payload
        self.files_by_pr = files_by_pr or {}
        self.checks_by_pr = checks_by_pr or {}
        self.comments_by_pr = comments_by_pr or {}
        self.login = login
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ["pr", "list"]:
            if self.list_payload is None:
                return 1, "", "boom"
            return 0, json.dumps(self.list_payload), ""
        if args[:2] == ["api", "user"]:
            # The author allowlist fallback: `gh api user --jq .login`.
            if self.login is None:
                return 1, "", "gh not authenticated"
            return 0, self.login + "\n", ""
        if args[0] == "api" and "/files" in args[1]:
            pr = int(args[1].rsplit("/", 2)[-2])
            files = self.files_by_pr.get(pr, ["docs/x.md"])
            if files is None:
                return 1, "", "boom"
            return 0, "\n".join(files) + ("\n" if files else ""), ""
        if args[:2] == ["pr", "checks"]:
            checks = self.checks_by_pr.get(int(args[2]), GREEN)
            if checks is None:
                return 1, "", "boom"
            return 0, json.dumps(checks), ""
        if args[:2] == ["pr", "view"]:
            bodies = self.comments_by_pr.get(int(args[2]), [_marker()])
            if bodies is None:
                return 1, "", "boom"
            payload = [
                {"author": {"login": b[0]}, "body": b[1]}
                if isinstance(b, tuple)
                else {"author": {"login": OWNER}, "body": b}
                for b in bodies
            ]
            return 0, json.dumps({"comments": payload}), ""
        return 1, "", f"unexpected: {args}"

    def mutating_calls(self) -> list[list[str]]:
        return [
            c for c in self.calls if c[:2] in (["pr", "merge"], ["pr", "ready"], ["pr", "comment"])
        ]


# ---------- pure pieces ---------------------------------------------


class TestDiscriminator:
    def test_branch_prefix(self) -> None:
        assert is_autodev_pr("claude/dispatch-45-2026-09-10", [])

    def test_label(self) -> None:
        assert is_autodev_pr("claude/agent-opened-2026-09-10", [AUTODEV_LABEL, "x"])

    def test_neither(self) -> None:
        assert not is_autodev_pr("claude/dispatch-pilot-2026-09-10", ["bug"])
        assert not is_autodev_pr("claude/dispatchx-1", [])


class TestCiState:
    def test_table(self) -> None:
        assert ci_state(None) == CI_UNKNOWN
        assert ci_state([]) == CI_NONE
        assert ci_state([Check("a", "pass"), Check("b", "fail")]) == CI_RED
        assert ci_state([Check("a", "pass"), Check("b", "cancel")]) == CI_RED
        assert ci_state([Check("a", "pass"), Check("b", "pending")]) == CI_PENDING
        assert ci_state([Check("a", "pass"), Check("b", "")]) == CI_PENDING
        assert ci_state([Check("a", "pass"), Check("b", "skipping")]) == CI_GREEN
        assert ci_state([Check("a", "skipping")]) == CI_INDETERMINATE  # no real pass
        assert ci_state([Check("a", "weird")]) == CI_INDETERMINATE


def _panel(bodies, head=HEAD, *, authors=TRUSTED, author=OWNER):
    """`panel_state` over comment bodies attributed to one author."""
    if bodies is None:
        return panel_state(None, head, authors=authors)
    return panel_state(_cs(bodies, author), head, authors=authors)


class TestPanelState:
    def test_absent(self) -> None:
        assert _panel(["just a human comment"]) == PANEL_ABSENT
        assert _panel([]) == PANEL_ABSENT

    def test_unknown_when_unreadable_or_full_page(self) -> None:
        assert _panel(None) == PANEL_UNKNOWN
        assert _panel(["x"] * 100) == PANEL_UNKNOWN

    def test_posted(self) -> None:
        assert _panel(["hi", _marker()]) == PANEL_POSTED

    def test_stale_sha(self) -> None:
        assert _panel([_marker(sha="deadbeefcafe")]) == PANEL_STALE
        assert _panel([_marker(sha="unknown")]) == PANEL_STALE

    def test_inconsistent(self) -> None:
        assert _panel([_marker(consistent="0")]) == PANEL_INCONSISTENT

    def test_degraded_statuses(self) -> None:
        assert _panel([_marker(status="panel_failed")]) == "degraded:panel_failed"
        assert _panel([_marker(status="skipped_too_large")]) == "degraded:skipped_too_large"

    def test_legacy_v1_marker_is_not_a_pass(self) -> None:
        legacy = "<!-- review: critical=0 high=0 medium=0 low=0 -->"
        assert _panel([legacy]) == "degraded:legacy_marker"

    def test_request_changes_is_not_a_pass(self) -> None:
        assert _panel([_marker(verdict="request_changes")]) == "not_approved:request_changes"

    def test_newest_marker_wins(self) -> None:
        assert _panel([_marker(sha="deadbeefcafe"), _marker()]) == PANEL_POSTED
        assert _panel([_marker(), _marker(sha="deadbeefcafe")]) == PANEL_STALE

    def test_parse_marker_fields(self) -> None:
        assert parse_review_marker("no marker") is None
        fields = parse_review_marker(_marker(low="3"))
        assert fields is not None and fields["low"] == "3" and fields["status"] == "posted"


class TestPanelRecordContract:
    """R11 — the #2169 record line, full-sha EQUALITY, author allowlisted."""

    def test_record_line_on_this_head_is_posted(self) -> None:
        assert _panel([_record()]) == PANEL_POSTED

    def test_record_line_for_another_head_is_stale(self) -> None:
        assert _panel([_record(OTHER_HEAD)]) == PANEL_STALE

    @pytest.mark.parametrize(
        "body",
        [
            "PANEL-VERDICT: MERGEABLE head=\n",  # the empty-sha forgery
            "PANEL-VERDICT: MERGEABLE head=0123456789ab\n",  # 12-char prefix
            f"PANEL-VERDICT: MERGEABLE head={HEAD[:39]}\n",  # 39 chars
            f"PANEL-VERDICT: MERGEABLE head={HEAD}0\n",  # 41 chars
            f"PANEL-VERDICT: HOLD head={HEAD}\n",  # not MERGEABLE
            f"see PANEL-VERDICT: MERGEABLE head={HEAD}\n",  # not at line start
        ],
    )
    def test_short_empty_or_wrong_verdict_never_parses(self, body: str) -> None:
        """`head_sha.startswith("")` was True — a bare `sha=` vouched for
        every commit. The regex now demands exactly 40 hex on its own line,
        so there is nothing for an equality test to be lenient about."""
        assert parse_panel_record(body) is None
        assert _panel([body]) == PANEL_ABSENT

    def test_prefix_of_the_head_is_not_equality(self) -> None:
        """A 40-char sha that is merely a *prefix-compatible* different
        commit still fails: the comparison is `==`, not `startswith`."""
        near = HEAD[:39] + ("f" if HEAD[39] != "f" else "0")
        assert _panel([_record(near)]) == PANEL_STALE

    def test_case_insensitive_sha(self) -> None:
        assert _panel([_record(HEAD.upper())]) == PANEL_POSTED

    def test_record_from_an_untrusted_author_is_not_a_pass(self) -> None:
        """An attestation anyone can write is not an attestation."""
        assert _panel([_record()], author="drive-by-contributor") == PANEL_UNTRUSTED

    def test_marker_from_an_untrusted_author_is_not_a_pass(self) -> None:
        assert _panel([_marker()], author="drive-by-contributor") == PANEL_UNTRUSTED

    def test_trusted_record_wins_over_an_untrusted_one(self) -> None:
        comments = [_c(_record(OTHER_HEAD), "stranger"), _c(_record(), OWNER)]
        assert panel_state(comments, HEAD, authors=TRUSTED) == PANEL_POSTED

    def test_untrusted_is_distinguishable_from_absent(self) -> None:
        assert _panel(["nothing here"], author="stranger") == PANEL_ABSENT

    def test_record_line_outranks_a_stale_marker(self) -> None:
        assert _panel([_marker(sha="deadbeefcafe"), _record()]) == PANEL_POSTED

    def test_a_fresh_marker_beats_an_older_stale_record(self) -> None:
        """Panel round 2, S3 — the mirror of the case above, which nothing
        tested and which the code got wrong.

        The docstring said "newest wins"; the code short-circuited on ANY
        record line before the marker was ever read. So a `PANEL-VERDICT`
        line, then a push that moved the head, then a fresh valid in-loop
        review left the PR permanently `panel:stale`: no comment of any kind
        could clear it again, and the operator saw a bare reason with nothing
        to act on. The newest TRUSTED comment decides, whichever shape it is.
        """
        comments = _cs([_record(OTHER_HEAD), _marker(sha=HEAD[:12])])
        assert panel_state(comments, HEAD, authors=TRUSTED) == PANEL_POSTED

    def test_an_older_marker_does_not_rescue_a_newer_stale_record(self) -> None:
        """Newest wins in BOTH directions — a stale record posted after a
        good marker still holds. Fail-closed is the direction that stays."""
        comments = _cs([_marker(sha=HEAD[:12]), _record(OTHER_HEAD)])
        assert panel_state(comments, HEAD, authors=TRUSTED) == PANEL_STALE

    def test_a_record_and_a_marker_in_one_comment_take_the_record(self) -> None:
        """Within a single comment the explicit contract line wins — it is
        the one a human deliberately wrote."""
        assert _panel([_record() + "\n" + _marker(sha="deadbeefcafe")]) == PANEL_POSTED

    def test_an_untrusted_newer_comment_does_not_displace_a_trusted_one(self) -> None:
        """`Newest` means newest TRUSTED: a stranger cannot invalidate a
        record by pasting a stale marker after it."""
        comments = [_c(_record(), OWNER), _c(_marker(sha="deadbeefcafe"), "stranger")]
        assert panel_state(comments, HEAD, authors=TRUSTED) == PANEL_POSTED

    def test_empty_author_allowlist_trusts_nobody(self) -> None:
        assert panel_state(_cs([_record()]), HEAD, authors=frozenset()) == PANEL_UNTRUSTED

    def test_author_match_is_case_insensitive(self) -> None:
        assert panel_state(_cs([_record()], "RaOlD"), HEAD, authors=TRUSTED) == PANEL_POSTED


class TestRecordAuthors:
    def test_env_allowlist_wins(self, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_PANEL_AUTHORS", " Alice , bob ,")
        assert record_authors(_FakeGh([])) == frozenset({"alice", "bob"})

    def test_falls_back_to_the_authenticated_gh_account(self, monkeypatch) -> None:
        monkeypatch.delenv("SIBYL_PANEL_AUTHORS", raising=False)
        assert record_authors(_FakeGh([], login="RaOlD")) == frozenset({"raold"})

    def test_unresolvable_allowlist_trusts_nobody(self, monkeypatch) -> None:
        """Fail-closed in the direction that never merges."""
        monkeypatch.delenv("SIBYL_PANEL_AUTHORS", raising=False)
        assert record_authors(_FakeGh([], login=None)) == frozenset()
        assert record_authors(None) == frozenset()

    def test_a_raising_gh_runner_still_trusts_nobody(self, monkeypatch) -> None:
        monkeypatch.delenv("SIBYL_PANEL_AUTHORS", raising=False)

        def _boom(_args):
            raise OSError("gh missing")

        assert record_authors(_boom) == frozenset()

    def test_the_env_var_is_the_one_the_merge_predicate_reads(self) -> None:
        """ONE allowlist, ONE name.

        The name is the whole contract: `docs/CI_GATES.md` tells the operator
        to set `SIBYL_PANEL_AUTHORS`, and a reader under any other name is
        unset on a correctly-configured fleet — which for this report means
        the operator's allowlist is silently discarded in favour of the `gh`
        account. Both halves of the chain are load-bearing: agreement with the
        predicate module's own constant (so the two cannot drift apart again
        without reddening), and the literal (so neither can drift away from
        the value `docs/CI_GATES.md` publishes to operators).
        """
        assert br.PANEL_AUTHORS_ENV == _predicates().PANEL_AUTHORS_ENV == "SIBYL_PANEL_AUTHORS"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            # The canonical form.
            ("raold", frozenset({"raold"})),
            # Surrounding whitespace, inner case, trailing empty part — the
            # three ways a hand-written allowlist differs from canonical.
            (" raold , Other ,", frozenset({"raold", "other"})),
            # A whitespace-only part. Pins `if part.strip()` against `if part`,
            # which would put a bare "" in one reader's set and not the other's
            # (panel round 1, DeepSeek).
            (" , raold ,   , ", frozenset({"raold"})),
            # Set-but-empty: both readers must land on the same empty set.
            ("", frozenset()),
            # Non-ASCII pins the case-fold OPERATION, not a reachable login
            # (GitHub logins are ASCII): `"ßob".lower()` is `"ßob"` but
            # `.casefold()` is `"ssob"`, so swapping one reader's `.lower()`
            # for `.casefold()` diverges here while every ASCII case above
            # stays green. The panel proposed U+0130 ("İother") for this; it
            # does NOT work — Python folds it to "i̇other" either way, and the
            # mutation survived the test until this input replaced it.
            ("ßob", frozenset({"ßob"})),
        ],
    )
    def test_both_readers_parse_one_value_identically(self, monkeypatch, raw, expected) -> None:
        """Same string in ⇒ same author set out, for BOTH readers.

        An operator who sets the variable once must not get a login trusted by
        one reader and not the other. Asserted as a property over the shapes a
        hand-written allowlist actually takes, not for one example — a single
        example is defeated by a one-character change to either parser.
        """
        monkeypatch.setenv("SIBYL_PANEL_AUTHORS", raw)
        # `login=` is deliberately NOT in `expected`: a reader that ignored the
        # env, or unioned it with the gh fallback, would fail here.
        assert record_authors(_FakeGh([], login="someone-else")) == expected
        assert _predicates().panel_authors() == expected

    def test_set_but_empty_trusts_nobody_and_never_consults_gh(self) -> None:
        """Set-but-empty is the one value that makes BOTH readers fail closed.

        `os.environ.get(...)` returning `""` must be honoured as a deliberate
        empty allowlist, not treated as unset. Relaxing the `raw is not None`
        guard to a truthiness test would fall through to the `gh` account and
        TRUST the repo owner while the predicate still refused every record —
        a divergence in the fail-OPEN direction (panel round 1, Kimi).
        """

        # The runner RECORDS rather than raising: `record_authors` catches
        # `Exception` broadly (an unreachable gh must hold, not raise), so a
        # runner that raised would be swallowed and the test could never fail.
        calls: list[list[str]] = []

        def _watch(args: list[str]) -> tuple[int, str, str]:
            calls.append(args)
            return 0, "someone-else", ""

        with patch.dict("os.environ", {"SIBYL_PANEL_AUTHORS": ""}):
            assert record_authors(_watch) == frozenset()
            assert _predicates().panel_authors() == frozenset()
        assert calls == [], "the gh fallback was consulted for a set-but-empty allowlist"

    def test_the_old_name_is_inert(self, monkeypatch) -> None:
        """`SIBYL_PANEL_RECORD_AUTHORS` is not read, and is not a fallback.

        Three panel legs independently named "quietly re-add the old name as a
        fallback" as the mutation that survives every other test here — and it
        would resurrect exactly the two-name drift this module was renamed to
        delete. Nothing else forbids a second name, so this does.
        """
        monkeypatch.delenv("SIBYL_PANEL_AUTHORS", raising=False)
        monkeypatch.setenv("SIBYL_PANEL_RECORD_AUTHORS", "mallory")
        assert record_authors(_FakeGh([], login="raold")) == frozenset({"raold"})


class TestDecide:
    @pytest.mark.parametrize(
        ("classification", "ci", "panel", "verdict"),
        [
            (SAFE, CI_GREEN, PANEL_POSTED, VERDICT_MERGE),
            (NEEDS_HUMAN, CI_GREEN, PANEL_POSTED, VERDICT_HOLD),
            (SAFE, CI_RED, PANEL_POSTED, VERDICT_HOLD),
            (SAFE, CI_GREEN, PANEL_ABSENT, VERDICT_HOLD),
            (NEEDS_HUMAN, CI_RED, PANEL_POSTED, VERDICT_HOLD),
            (NEEDS_HUMAN, CI_GREEN, PANEL_ABSENT, VERDICT_HOLD),
            (SAFE, CI_RED, PANEL_ABSENT, VERDICT_HOLD),
            (NEEDS_HUMAN, CI_RED, PANEL_ABSENT, VERDICT_HOLD),
            # anything short of GREEN / POSTED holds
            (SAFE, CI_PENDING, PANEL_POSTED, VERDICT_HOLD),
            (SAFE, CI_UNKNOWN, PANEL_POSTED, VERDICT_HOLD),
            (SAFE, CI_GREEN, PANEL_STALE, VERDICT_HOLD),
            (SAFE, CI_GREEN, PANEL_UNKNOWN, VERDICT_HOLD),
            ("unknown", CI_GREEN, PANEL_POSTED, VERDICT_HOLD),
        ],
    )
    def test_truth_table(self, classification, ci, panel, verdict) -> None:
        got, reason = decide(classification, ci, panel)
        assert got == verdict
        if verdict == VERDICT_HOLD:
            # every failing leg is NAMED
            if classification != SAFE:
                assert f"paths:{classification}" in reason
            if ci != CI_GREEN:
                assert f"ci:{ci}" in reason
            if panel != PANEL_POSTED:
                assert f"panel:{panel}" in reason
        assert REASON_LIST_TRUNCATED not in reason

    def test_a_truncated_listing_holds_an_otherwise_perfect_row(self) -> None:
        """R7: if the listing cannot be proven complete, no row may say merge
        — an omitted PR is invisible, and 'merge' on a partial view is a
        claim about a whole the tool never saw."""
        got, reason = decide(SAFE, CI_GREEN, PANEL_POSTED, list_truncated=True)
        assert got == VERDICT_HOLD
        assert reason.startswith(REASON_LIST_TRUNCATED)


class TestTaskJoin:
    def test_joins_on_pr_number_not_url_string(self) -> None:
        t1 = SimpleNamespace(dispatch_id=1, pr_url="https://github.com/sibyl-o/sibyl/pull/10")
        t2 = SimpleNamespace(dispatch_id=2, pr_url="https://github.com/sibyl-o/sibyl/pull/11/")
        t3 = SimpleNamespace(dispatch_id=3, pr_url=None)
        m = tasks_by_pr_number([t3, t2, t1])  # type: ignore[list-item]
        assert m[10].dispatch_id == 1 and m[11].dispatch_id == 2 and 3 not in m

    def test_newest_task_wins_on_collision(self) -> None:
        a = SimpleNamespace(dispatch_id=1, pr_url="https://x/pull/5")
        b = SimpleNamespace(dispatch_id=9, pr_url="https://x/pull/5")
        assert tasks_by_pr_number([b, a])[5].dispatch_id == 9  # type: ignore[list-item]


# ---------- build_report ----------------------------------------------


def _task(dispatch_id: int, pr: int, **payload: Any):
    return SimpleNamespace(
        dispatch_id=dispatch_id,
        pr_url=f"https://github.com/sibyl-o/sibyl/pull/{pr}",
        payload=payload,
    )


class TestBuildReport:
    def test_gh_list_failure_is_none(self) -> None:
        assert build_report(gh_runner=_FakeGh(None), tasks=[], now=NOW) is None

    def test_rows_verdicts_and_window(self) -> None:
        gh = _FakeGh(
            [
                _pr(10),  # safe docs, green, posted → merge
                _pr(11, title="dispatch 46: touch | risk"),  # needs_human paths
                _pr(12, created="2026-09-01T10:00:00Z", updated="2026-09-01T10:00:00Z"),  # older
                _pr(13, head="claude/other-2026-09-10"),  # not autodev — excluded entirely
                _pr(14, head="claude/agent-2026-09-10", labels=[AUTODEV_LABEL]),  # by label
            ],
            files_by_pr={11: ["src/sibyl/risk/kill_switch.py"], 14: None},
            checks_by_pr={14: RED},
            comments_by_pr={14: [_marker(sha="deadbeefcafe")]},
        )
        tasks = [
            _task(45, 10, **{"class": "docs", "source": "docs/superpowers/plans/p.md"}),
            _task(46, 11, **{"class": "code"}),
        ]
        rep = build_report(gh_runner=gh, tasks=tasks, now=NOW, since_hours=24.0)
        assert rep is not None
        # R8: every open autodev PR is evaluated, #12 (outside the window) too.
        assert [r.number for r in rep.rows] == [10, 11, 12, 14]
        assert rep.older == [12]
        assert rep.truncated is False
        by = {r.number: r for r in rep.rows}
        assert by[10].verdict == VERDICT_MERGE and by[10].classification == SAFE
        assert by[10].dispatch_id == 45 and by[10].task_class == "docs"
        assert by[10].task_source == "docs/superpowers/plans/p.md"
        assert by[10].age_hours == pytest.approx(3.0)
        assert by[10].new_since is True
        assert by[11].verdict == VERDICT_HOLD and "paths:needs_human" in by[11].reason
        assert by[11].task_class == "code" and by[11].task_source is None
        # #14: unreadable files → unknown paths, red CI, stale panel — all three named
        assert by[14].verdict == VERDICT_HOLD
        assert by[14].classification == "unknown"
        assert "paths:unknown" in by[14].reason and "ci:red" in by[14].reason
        assert f"panel:{PANEL_STALE}" in by[14].reason
        assert by[14].dispatch_id is None
        assert rep.n_merge == 2 and rep.n_hold == 2
        # THE invariant: nothing mutating was ever issued.
        assert gh.mutating_calls() == []

    def test_older_prs_are_evaluated_not_reduced_to_a_number(self) -> None:
        """R8: before this, a PR quiet for >24h was appended to `older` and
        `continue`d — the operator saw a number with no paths/CI/panel legs
        and could not tell an unevaluated PR from a genuinely-held one."""
        gh = _FakeGh(
            [_pr(12, created="2026-09-01T10:00:00Z", updated="2026-09-01T10:00:00Z")],
            files_by_pr={12: ["src/sibyl/risk/kill_switch.py"]},
        )
        rep = build_report(gh_runner=gh, tasks=None, now=NOW, since_hours=24.0)
        assert rep is not None
        assert rep.older == [12]
        row = rep.rows[0]
        assert row.number == 12 and row.new_since is False
        assert row.classification == NEEDS_HUMAN  # actually classified
        assert row.ci == CI_GREEN and row.panel == PANEL_POSTED
        assert "paths:needs_human" in row.reason
        assert row.as_dict()["new_since"] is False

    def test_window_zero_includes_everything(self) -> None:
        gh = _FakeGh([_pr(12, created="2026-09-01T10:00:00Z", updated="2026-09-01T10:00:00Z")])
        rep = build_report(gh_runner=gh, tasks=None, now=NOW, since_hours=0)
        assert rep is not None and [r.number for r in rep.rows] == [12] and rep.older == []

    def test_unparseable_updated_at_stays_visible(self) -> None:
        gh = _FakeGh([_pr(12, updated="garbage")])
        rep = build_report(gh_runner=gh, tasks=None, now=NOW, since_hours=24.0)
        assert rep is not None and [r.number for r in rep.rows] == [12]
        assert rep.older == []

    def test_full_listing_page_marks_truncated_and_holds_every_row(self) -> None:
        """R7: `pr list` returning the full budget is not proof of
        exhaustion, so the report says so and no row may read merge."""
        gh = _FakeGh([_pr(n) for n in range(1, PR_LIST_LIMIT + 1)])
        rep = build_report(gh_runner=gh, tasks=None, now=NOW, since_hours=0)
        assert rep is not None
        assert rep.truncated is True and rep.as_dict()["truncated"] is True
        assert rep.n_merge == 0
        assert all(REASON_LIST_TRUNCATED in r.reason for r in rep.rows)
        assert "truncated=true" in render_markdown(rep)

    def test_list_asks_for_the_full_exhaustion_budget(self) -> None:
        gh = _FakeGh([_pr(10)])
        build_report(gh_runner=gh, tasks=None, now=NOW)
        list_call = next(c for c in gh.calls if c[:2] == ["pr", "list"])
        assert "--limit" in list_call
        assert list_call[list_call.index("--limit") + 1] == str(PR_LIST_LIMIT)

    def test_rename_out_of_a_guarded_tree_classifies_needs_human(self) -> None:
        """R2: GitHub reports a rename as ONE entry whose `filename` is the
        DESTINATION. Classifying destinations alone read
        `git mv src/sibyl/risk/x.py docs/x.md` as a safe docs edit."""
        gh = _FakeGh([_pr(10)], files_by_pr={10: ["docs/x.md", "src/sibyl/risk/x.py"]})
        rep = build_report(gh_runner=gh, tasks=None, now=NOW)
        assert rep is not None
        assert rep.rows[0].classification == NEEDS_HUMAN
        assert rep.rows[0].verdict == VERDICT_HOLD
        files_call = next(c for c in gh.calls if c[0] == "api" and "/files" in c[1])
        # The jq expression must emit BOTH ends of a rename.
        assert ".previous_filename" in files_call[-1] and ".filename" in files_call[-1]

    def test_per_pr_gh_failures_degrade_that_row_to_hold(self) -> None:
        gh = _FakeGh([_pr(10)], checks_by_pr={10: None}, comments_by_pr={10: None})
        rep = build_report(gh_runner=gh, tasks=None, now=NOW)
        assert rep is not None
        row = rep.rows[0]
        assert row.ci == CI_UNKNOWN and row.panel == PANEL_UNKNOWN and row.verdict == VERDICT_HOLD

    def test_as_dict_declares_zero_merges(self) -> None:
        rep = build_report(gh_runner=_FakeGh([_pr(10)]), tasks=None, now=NOW)
        assert rep is not None
        d = rep.as_dict()
        assert d["merges_performed"] == 0 and d["n_merge"] == 1
        assert d["rows"][0]["verdict"] == VERDICT_MERGE


# ---------- rendering ---------------------------------------------------


class TestRender:
    def _report(self):
        gh = _FakeGh(
            [
                _pr(10),
                _pr(11, title="dispatch 46: touch | risk"),
                _pr(12, created="2026-09-01T10:00:00Z", updated="2026-09-01T10:00:00Z"),
            ],
            files_by_pr={11: ["src/sibyl/risk/kill_switch.py"]},
        )
        rep = build_report(gh_runner=gh, tasks=[_task(45, 10, **{"class": "docs"})], now=NOW)
        assert rep is not None
        return rep

    def test_markdown(self) -> None:
        md = render_markdown(self._report())
        assert md.startswith(
            "## autodev batch — 2026-09-10 13:00 UTC · new-since 24h · 3 PR(s): 2 merge / 1 hold"
        )
        assert "| PR | title | age | new | paths | CI | panel | task | verdict |" in md
        assert (
            "| #10 | dispatch 45: sync README | 3h | · | safe | green | posted "
            "| d45 · docs | **merge** |" in md
        )
        assert "touch \\| risk" in md  # pipe escaped inside the table
        assert "- #10 verdict: merge" in md
        assert "- #11 verdict: hold: paths:needs_human" in md
        # R8: #12 is a full row AND is annotated as quiet, not demoted to a number.
        assert "- #12 verdict: merge" in md
        assert "no activity in the last 24h: #12" in md
        assert "truncated" not in md
        assert "This report never merges" in md

    def test_text(self) -> None:
        txt = render_text(self._report())
        assert "#10 MERGE" in txt and "#11 HOLD — paths:needs_human" in txt
        assert "https://github.com/sibyl-o/sibyl/pull/10" in txt
        assert "No activity in the last 24h (still evaluated above): #12" in txt
        assert "|" not in txt.replace("touch | risk", "")  # no table markup for Telegram

    def test_empty(self) -> None:
        rep = build_report(gh_runner=_FakeGh([]), tasks=None, now=NOW)
        assert rep is not None
        assert "No open autodev PRs" in render_markdown(rep)
        assert "No open autodev PRs" in render_text(rep)


class _FakeTransport:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[tuple[str, str]] = []

    def send(self, headline: str, body: str) -> bool:
        self.sent.append((headline, body))
        return self.ok


class TestPost:
    def test_post_uses_text_rendering(self) -> None:
        rep = build_report(gh_runner=_FakeGh([_pr(10)]), tasks=None, now=NOW)
        assert rep is not None
        tr = _FakeTransport()
        assert post_report(rep, transport=tr) is True
        headline, body = tr.sent[0]
        assert headline == "1 PR(s): 1 merge / 0 hold"
        assert body == render_text(rep)

    def test_post_reports_unconfirmed_send(self) -> None:
        rep = build_report(gh_runner=_FakeGh([]), tasks=None, now=NOW)
        assert rep is not None
        assert post_report(rep, transport=_FakeTransport(ok=False)) is False

    def test_default_transport_is_the_verdict_telegram_transport(self) -> None:
        from sibyl.monitoring.verdict_transport import TelegramTransport

        tr = br.default_transport()
        assert isinstance(tr, TelegramTransport) and tr.prefix == "🗂 autodev batch"


# ---------- CLI ---------------------------------------------------------


class TestBatchReportCli:
    def _invoke(self, args, gh, *, tasks=None, transport=None):
        from contextlib import ExitStack

        from sibyl.cli import app

        fake_queue = SimpleNamespace(list_tasks=lambda limit=300: list(tasks or []))
        with ExitStack() as stack:
            stack.enter_context(
                patch("sibyl.dispatch.reconcile._default_gh_runner", return_value=gh)
            )
            stack.enter_context(
                patch("sibyl.dispatch.queue.DispatchQueue", return_value=fake_queue)
            )
            if transport is not None:
                stack.enter_context(
                    patch("sibyl.dispatch.batch_report.default_transport", return_value=transport)
                )
            return CliRunner().invoke(app, ["dispatch", "batch-report", *args])

    def test_markdown_default(self) -> None:
        gh = _FakeGh([_pr(10)])
        res = self._invoke([], gh, tasks=[_task(45, 10, **{"class": "docs"})])
        assert res.exit_code == 0, res.output
        assert "## autodev batch" in res.output and "- #10 verdict: merge" in res.output
        assert gh.mutating_calls() == []

    def test_json(self) -> None:
        res = self._invoke(["--json", "--since-hours", "0"], _FakeGh([_pr(10)]))
        assert res.exit_code == 0, res.output
        data = json.loads(res.stdout.strip().splitlines()[-1])
        assert data["since_hours"] == 0.0 and data["rows"][0]["number"] == 10
        assert data["merges_performed"] == 0

    def test_gh_failure_exits_1(self) -> None:
        res = self._invoke([], _FakeGh(None))
        assert res.exit_code == 1 and "gh pr list failed" in res.output

    def test_post_ok(self) -> None:
        tr = _FakeTransport()
        res = self._invoke(["--post"], _FakeGh([_pr(10)]), transport=tr)
        assert res.exit_code == 0, res.output
        assert len(tr.sent) == 1 and "posted to Telegram" in res.output

    def test_post_unconfirmed_exits_1(self) -> None:
        res = self._invoke(["--post"], _FakeGh([_pr(10)]), transport=_FakeTransport(ok=False))
        assert res.exit_code == 1 and "not confirmed" in res.output

    def test_queue_outage_still_reports(self) -> None:
        from sibyl.cli import app

        class _Boom:
            def list_tasks(self, limit=300):
                raise RuntimeError("pg down")

        gh = _FakeGh([_pr(10)])
        with (
            patch("sibyl.dispatch.reconcile._default_gh_runner", return_value=gh),
            patch("sibyl.dispatch.queue.DispatchQueue", return_value=_Boom()),
        ):
            res = CliRunner().invoke(app, ["dispatch", "batch-report"])
        assert res.exit_code == 0, res.output
        assert "queue unavailable" in res.output and "- #10 verdict: merge" in res.output
