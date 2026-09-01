"""Task 9: verdict_shepherd.poll_merged_adjudications — the ledger writer.

F7 Critical #1: the PR body mirror is EMPTY by construction (T6 lints the
draft's decision block empty; the operator fills it in the memo FILE via the
GitHub UI before merging). This function's entire reason to exist is reading
that FILE at the merge SHA — never the body. `TestValidBlock`'s first test is
the named discriminator: its fixture PR carries an empty `body` and a memo
FILE with a real filled block, so an implementation that (wrongly) parsed
`pr["body"]` would see nothing and produce a `parse_error` row instead of the
expected `adopt` row.

Fakes: `_FakeListPrs`/`_FakeReadMergedMemo` stand in for the two injected,
already-marshaled callables `poll_merged_adjudications` consumes (`list_prs`,
`read_merged_memo`) — the brief pins these at a HIGHER level than Task 8's
raw `run_git`/`run_gh` subprocess seam, so these fakes return already-parsed
Python values (a `list[dict]` / a decoded `str`), not JSON text. Real `gh
2.98` shapes are pinned separately for `make_real_list_prs`/
`make_real_read_merged_memo` (`TestRealBackings`), which DO sit at the raw
`run_gh` subprocess level and were checked against the actual `gh` binary on
this box (`gh pr list --json number,url,mergeCommit,files,body,closedAt` and
`gh api repos/.../contents/...?ref=...`).
"""

from __future__ import annotations

import base64
import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.shepherd_memo import DECISION_FENCE
from sibyl.monitoring.shepherd_store import (
    PILOT_IDENTITIES,
    Adjudication,
    ShepherdJob,
    ShepherdStore,
    eligible,
)
from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_shepherd import (
    make_real_list_prs,
    make_real_read_merged_memo,
    poll_merged_adjudications,
)

_IDENTITY = PILOT_IDENTITIES["a7"]
_MEMO_PATH = "docs/adjudications/RSI-A7/abc12345.md"
_PR_URL = "https://github.com/sibyl-o/sibyl/pull/9001"
_MERGE_SHA = "deadbeefcafe1234"


def _job(**kw: object) -> ShepherdJob:
    base: dict[str, object] = dict(
        identity=_IDENTITY,
        campaign="RSI-A7",
        outcome="TERMINAL",
        pr_url=_PR_URL,
        created_at=1_000_000.0,
        paged_at=None,
        repaged_at=None,
        status="open",
    )
    base.update(kw)
    return ShepherdJob(**base)  # type: ignore[arg-type]


def _v(**kw: object) -> Verdict:
    base: dict[str, object] = dict(
        source="data/research/rsi_run4_a7/outcome.json",
        run="rsi_run4_a7",
        attempt="-",
        kind="outcome",
        outcome="TERMINAL",
        actionable=True,
        headline="a second, independent RSI-A7 verdict",
        content_sha256="f" * 64,
    )
    base.update(kw)
    return Verdict(**base)  # type: ignore[arg-type]


def _filled_block(
    *,
    identity: tuple[str, str, str, str] = _IDENTITY,
    decision: str = "adopt",
    chosen_option: str = "option-1",
    operator_note: str = "going with option 1",
    decided_at: str = "2026-09-01T10:00:00Z",
) -> str:
    return (
        f"{DECISION_FENCE}\n"
        f"run: {identity[0]}\n"
        f"attempt: {identity[1]}\n"
        f"kind: {identity[2]}\n"
        f"content_sha256: {identity[3]}\n"
        f"decision: {decision}\n"
        f"chosen_option: {chosen_option}\n"
        f"operator_note: {operator_note}\n"
        f"decided_at: {decided_at}\n"
        "```\n"
    )


def _memo_with_block(block: str) -> str:
    return (
        "# Adjudication Memo — RSI-A7\n\n"
        "some memo prose the merge poll never reads deeply.\n\n"
        "## Option (option-1): Do the thing\n\nsome option prose.\n\n" + block
    )


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


class _FakeTransport:
    """Models `TelegramTransport`'s `.send(headline, body) -> bool` shape —
    the same surface `page`/`maybe_repage` (Task 8) already consume."""

    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[tuple[str, str]] = []

    def send(self, headline: str, body: str) -> bool:
        self.sent.append((headline, body))
        return self.ok


class _FakeListPrs:
    def __init__(
        self,
        *,
        merged: list[dict[str, Any]] | None = None,
        closed: list[dict[str, Any]] | None = None,
    ) -> None:
        self._rows = {"merged": merged or [], "closed": closed or []}
        self.calls: list[str] = []

    def __call__(self, state: str) -> list[dict[str, Any]]:
        self.calls.append(state)
        return self._rows[state]


class _FakeReadMergedMemo:
    def __init__(self, text_by_path_sha: dict[tuple[str, str], str]) -> None:
        self._text = text_by_path_sha
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, owner_repo: str, path: str, sha: str) -> str:
        self.calls.append((owner_repo, path, sha))
        return self._text[(path, sha)]


def _pr(
    *,
    url: str = _PR_URL,
    number: int = 9001,
    path: str = _MEMO_PATH,
    sha: str | None = _MERGE_SHA,
    closed_at: str = "2026-09-01T10:05:00Z",
    body: str = "",
    extra_files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    files = [{"path": path, "additions": 1, "deletions": 0, "changeType": "ADDED"}]
    if extra_files:
        files.extend(extra_files)
    row: dict[str, Any] = {
        "number": number,
        "url": url,
        "files": files,
        "body": body,
        "closedAt": closed_at,
        "mergeCommit": {"oid": sha} if sha is not None else None,
    }
    return row


# ---------------------------------------------------------------------------


class TestValidBlock:
    def test_identity_reconstructed_from_the_block_not_the_body(self, tmp_path: Path) -> None:
        """THE discriminator (task-9 brief Step 1): `body=""` on the PR row.
        An implementation that parsed `pr["body"]` instead of the memo FILE
        would see nothing (`parse_decision_block("")` -> `ParseError`) and
        this row would come back `decision="parse_error"`, not `"adopt"` —
        reddening this exact assertion."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))

        memo = _memo_with_block(_filled_block(decided_at="2026-09-01T10:00:00Z"))
        pr = _pr(body="")  # EMPTY by construction — never the parse source
        list_prs = _FakeListPrs(merged=[pr])
        read_memo = _FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo})
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store, list_prs=list_prs, read_merged_memo=read_memo, transport=transport
        )
        result = outcome.rows

        assert outcome.conflict_pages == 0
        assert result == [
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=_epoch("2026-09-01T10:00:00Z"),
                decision="adopt",
                chosen_option="option-1",
                pr_url=_PR_URL,
                merge_commit_sha=_MERGE_SHA,
                operator_note="going with option 1",
            )
        ]
        assert store.adjudications() == result
        assert transport.sent == []  # a valid decision never pages

    def test_job_closed_to_done_and_coalescing_key_released(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo = _memo_with_block(_filled_block())
        poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=_FakeTransport(),
        )

        assert store.open_job_for("RSI-A7", "TERMINAL") is None
        [got] = store.jobs()
        assert got.status == "done"

    def test_a_new_identity_of_the_same_pair_is_eligible_after_closure(
        self, tmp_path: Path
    ) -> None:
        """F7 #4's second pin: closing the job releases the (campaign,
        outcome) coalescing key, so a genuinely NEW identity of the same
        pair takes the pack -> new-PR path (verified against the real
        `shepherd_store.eligible()`, not re-implemented here)."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo = _memo_with_block(_filled_block())
        poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=_FakeTransport(),
        )

        new_v = _v()
        assert eligible([new_v], store=store, allowlist=None) == [new_v]

    def test_duplicate_poll_folds_to_one_row(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo = _memo_with_block(_filled_block())
        list_prs = _FakeListPrs(merged=[_pr()])
        read_memo = _FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo})

        first = poll_merged_adjudications(
            store, list_prs=list_prs, read_merged_memo=read_memo, transport=_FakeTransport()
        ).rows
        second = poll_merged_adjudications(
            store, list_prs=list_prs, read_merged_memo=read_memo, transport=_FakeTransport()
        ).rows

        assert len(first) == 1
        assert second == []
        assert len(store.adjudications()) == 1

    def test_blank_chosen_option_parses_to_none(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo = _memo_with_block(
            _filled_block(decision="park", chosen_option="", operator_note="parking for now")
        )
        [row] = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=_FakeTransport(),
        ).rows
        assert row.decision == "park"
        assert row.chosen_option is None

    def test_unparseable_decided_at_downgrades_to_parse_error(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open", paged_at=None))
        memo = _memo_with_block(_filled_block(decided_at="not-a-real-timestamp"))
        [row] = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=_FakeTransport(),
        ).rows
        assert row.decision == "parse_error"
        assert "decided_at" in row.operator_note


class TestMalformedBlock:
    def test_missing_fence_appends_parse_error_row_and_pages(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open", paged_at=None))
        memo = "# Adjudication Memo\n\nno decision block anywhere in this file.\n"
        transport = _FakeTransport()

        [row] = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=transport,
        ).rows

        assert row.decision == "parse_error"
        assert row.identity == _IDENTITY  # recovered from the job, not the text
        assert row.pr_url == _PR_URL
        assert row.merge_commit_sha == _MERGE_SHA

        # one page, routed through append_page, and it names the PR url
        assert len(transport.sent) == 1
        headline, body = transport.sent[0]
        assert _PR_URL in (headline + body)
        [got] = store.jobs()
        assert got.paged_at is not None
        assert got.status == "done"  # job closure still runs on a malformed merge

    def test_page_cap_already_exhausted_still_records_row_but_skips_the_page(
        self, tmp_path: Path
    ) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        store.append_page(_IDENTITY, at=100.0, kind="initial")
        store.append_page(_IDENTITY, at=200.0, kind="repage")
        memo = "no fence here\n"
        transport = _FakeTransport()

        [row] = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=transport,
        ).rows

        assert row.decision == "parse_error"
        assert transport.sent == []  # cap already spent; row is still written, never silently

    def test_duplicate_poll_does_not_repage(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open", paged_at=None))
        memo = "no fence here\n"
        list_prs = _FakeListPrs(merged=[_pr()])
        read_memo = _FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo})

        t1 = _FakeTransport()
        poll_merged_adjudications(
            store, list_prs=list_prs, read_merged_memo=read_memo, transport=t1
        )
        t2 = _FakeTransport()
        second = poll_merged_adjudications(
            store, list_prs=list_prs, read_merged_memo=read_memo, transport=t2
        ).rows

        assert len(t1.sent) == 1
        assert second == []
        assert t2.sent == []  # duplicate poll of an already-recorded PR pages nobody again

    def test_no_matching_job_raises_loudly(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)  # no job on record at all
        memo = "no fence here\n"

        with pytest.raises(RuntimeError):
            poll_merged_adjudications(
                store,
                list_prs=_FakeListPrs(merged=[_pr()]),
                read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
                transport=_FakeTransport(),
            )


class TestWithdrawn:
    def test_closed_unmerged_pr_appends_withdrawn_row_and_releases_the_key(
        self, tmp_path: Path
    ) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        pr = _pr(sha=None, closed_at="2026-09-02T08:00:00Z")

        [row] = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(closed=[pr]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        ).rows

        assert row.decision == "withdrawn"
        assert row.identity == _IDENTITY
        assert row.chosen_option is None
        assert row.decided_at == _epoch("2026-09-02T08:00:00Z")
        assert store.open_job_for("RSI-A7", "TERMINAL") is None
        assert _IDENTITY not in {j.identity for j in store.jobs() if j.status == "open"}

    def test_never_pages(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        transport = _FakeTransport()
        poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(closed=[_pr(sha=None)]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=transport,
        )
        assert transport.sent == []

    def test_two_coalesced_identities_each_get_their_own_withdrawn_row(
        self, tmp_path: Path
    ) -> None:
        other = ("rsi_run4_a7", "-", "outcome", "e" * 64)
        store = ShepherdStore(tmp_path)
        store.append_job(_job(identity=_IDENTITY, status="open"))
        store.append_job(_job(identity=other, status="open"))

        rows = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(closed=[_pr(sha=None)]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        ).rows

        assert {r.identity for r in rows} == {_IDENTITY, other}
        assert all(r.decision == "withdrawn" for r in rows)
        assert {j.status for j in store.jobs()} == {"withdrawn"}

    def test_no_matching_job_raises_loudly(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        with pytest.raises(RuntimeError):
            poll_merged_adjudications(
                store,
                list_prs=_FakeListPrs(closed=[_pr(sha=None)]),
                read_merged_memo=_FakeReadMergedMemo({}),
                transport=_FakeTransport(),
            )


class TestConflictingAdjudication:
    """Ruling 14 (task-9 fix round 1): reachable path a review found —
    `parse_error` deliberately re-enters eligibility, so a NEW draft PR can
    open for an identity that ALSO has an operator fix-PR (the parse_error
    page's own suggested remedy) in flight. If both eventually merge, the
    ledger must keep the FIRST terminal decision and never let fold-latest-
    wins silently reverse it."""

    _PR_URL_B = "https://github.com/sibyl-o/sibyl/pull/9002"
    _MEMO_PATH_B = "docs/adjudications/RSI-A7/def67890.md"
    _MERGE_SHA_B = "cafebabefeed0000"

    def test_second_merged_pr_for_an_already_adjudicated_identity_is_dropped_and_pages(
        self, tmp_path: Path
    ) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo_a = _memo_with_block(_filled_block(decision="adopt"))
        first = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo_a}),
            transport=_FakeTransport(),
        ).rows
        assert [r.decision for r in first] == ["adopt"]

        # A SECOND PR for the SAME identity now also merges a (syntactically
        # valid) decision block — e.g. the operator's manual fix-PR landing
        # after an earlier parse_error re-entered eligibility and a fresh
        # auto-drafted PR (this one, PR B) was already in flight too.
        store.append_job(
            _job(identity=_IDENTITY, pr_url=self._PR_URL_B, status="open", paged_at=None)
        )
        memo_b = _memo_with_block(_filled_block(decision="reject"))
        transport = _FakeTransport()
        pr_b = _pr(url=self._PR_URL_B, path=self._MEMO_PATH_B, sha=self._MERGE_SHA_B)

        second = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[pr_b]),
            read_merged_memo=_FakeReadMergedMemo({(self._MEMO_PATH_B, self._MERGE_SHA_B): memo_b}),
            transport=transport,
        )

        assert second.rows == []  # no second row written
        # Ruling 18: the row list cannot represent this event (nothing is
        # written by design), so the CONFIRMED page is counted out separately
        # — that count is what makes the tick report a detection.
        assert second.conflict_pages == 1
        assert [a.decision for a in store.adjudications()] == ["adopt"]  # first decision kept
        [job_b] = [j for j in store.jobs() if j.pr_url == self._PR_URL_B]
        assert job_b.status == "done"  # the second PR's job still closes
        assert len(transport.sent) == 1  # best-effort page, same cap semantics
        headline, body = transport.sent[0]
        assert "conflicting" in (headline + body).lower()
        assert self._PR_URL_B in (headline + body)

    def test_withdrawn_pr_for_an_already_adjudicated_identity_is_dropped_and_pages(
        self, tmp_path: Path
    ) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo_a = _memo_with_block(_filled_block(decision="adopt"))
        poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo_a}),
            transport=_FakeTransport(),
        )

        # A second PR for the SAME identity is closed WITHOUT merging.
        store.append_job(
            _job(identity=_IDENTITY, pr_url=self._PR_URL_B, status="open", paged_at=None)
        )
        transport = _FakeTransport()
        pr_b = _pr(url=self._PR_URL_B, path=self._MEMO_PATH_B, sha=None)

        second = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(closed=[pr_b]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=transport,
        )

        assert second.rows == []
        assert second.conflict_pages == 1
        assert [a.decision for a in store.adjudications()] == ["adopt"]
        [job_b] = [j for j in store.jobs() if j.pr_url == self._PR_URL_B]
        assert job_b.status == "done"  # NOT "withdrawn" — a real decision exists elsewhere
        assert len(transport.sent) == 1
        headline, body = transport.sent[0]
        assert "conflicting" in (headline + body).lower()

    def test_an_unconfirmed_conflict_page_is_not_counted(self, tmp_path: Path) -> None:
        """`conflict_pages` is a CONFIRMED-send counter, like every other page
        counter here (global constraints). A transport that refused delivered
        nothing to the operator, so it must not report a detection to the
        tick — counting the attempt would make exit 42 mean "we tried"."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo_a = _memo_with_block(_filled_block(decision="adopt"))
        poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo_a}),
            transport=_FakeTransport(),
        )
        store.append_job(
            _job(identity=_IDENTITY, pr_url=self._PR_URL_B, status="open", paged_at=None)
        )
        memo_b = _memo_with_block(_filled_block(decision="reject"))
        transport = _FakeTransport(ok=False)

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(
                merged=[_pr(url=self._PR_URL_B, path=self._MEMO_PATH_B, sha=self._MERGE_SHA_B)]
            ),
            read_merged_memo=_FakeReadMergedMemo({(self._MEMO_PATH_B, self._MERGE_SHA_B): memo_b}),
            transport=transport,
        )

        assert len(transport.sent) == 1, "the send was attempted"
        assert outcome.conflict_pages == 0, "...but never confirmed"

    def test_duplicate_poll_of_the_conflicting_pr_does_not_repage(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo_a = _memo_with_block(_filled_block(decision="adopt"))
        poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo_a}),
            transport=_FakeTransport(),
        )
        store.append_job(
            _job(identity=_IDENTITY, pr_url=self._PR_URL_B, status="open", paged_at=None)
        )
        memo_b = _memo_with_block(_filled_block(decision="reject"))
        list_prs_b = _FakeListPrs(
            merged=[_pr(url=self._PR_URL_B, path=self._MEMO_PATH_B, sha=self._MERGE_SHA_B)]
        )
        read_memo_b = _FakeReadMergedMemo({(self._MEMO_PATH_B, self._MERGE_SHA_B): memo_b})

        t1 = _FakeTransport()
        first = poll_merged_adjudications(
            store, list_prs=list_prs_b, read_merged_memo=read_memo_b, transport=t1
        )
        t2 = _FakeTransport()
        second = poll_merged_adjudications(
            store, list_prs=list_prs_b, read_merged_memo=read_memo_b, transport=t2
        )

        assert len(t1.sent) == 1
        assert t2.sent == []
        # `conflict_pages` counts CONFIRMED sends, so it must track the
        # transport exactly — a repeat poll that (correctly) sends nothing
        # must not report a phantom detection to the tick.
        assert (first.conflict_pages, second.conflict_pages) == (1, 0)


class TestClosureSurvivesACrashBetweenAppendAndClose:
    """The Important fix (whole-branch review): `_already_recorded`'s
    early-`continue` used to skip job closure entirely at all three sites
    (`_poll_merged`'s valid branch, its malformed branch, `_poll_withdrawn`).
    If a crash landed between `store.append_adjudication` and the matching
    close call, the row was on the ledger but the job stayed "open"
    forever — every later poll would hit `_already_recorded` and `continue`
    right past closure again (preflight lies, spurious 24h repage, and
    under `--general` the held coalescing key folds future same-pair
    verdicts onto an already-answered PR).

    Each test simulates the crash window directly — seed the adjudication
    row via `store.append_adjudication` but leave the job `"open"` (as if
    `_close_jobs_for_pr`/`_close_job` never ran) — then re-polls the same
    PR and asserts the job folds closed, with no new row and no page."""

    def test_valid_merged_branch_closes_the_orphaned_job(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))  # crash window: never closed
        store.append_adjudication(
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=_epoch("2026-09-01T10:00:00Z"),
                decision="adopt",
                chosen_option="option-1",
                pr_url=_PR_URL,
                merge_commit_sha=_MERGE_SHA,
                operator_note="going with option 1",
            )
        )
        memo = _memo_with_block(_filled_block(decided_at="2026-09-01T10:00:00Z"))
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=transport,
        )

        assert outcome.rows == []  # the ledger already had this row
        assert len(store.adjudications()) == 1  # still exactly one — no duplicate
        assert store.open_job_for("RSI-A7", "TERMINAL") is None  # no longer wedged open
        [got] = store.jobs()
        assert got.status == "done"
        assert transport.sent == []  # a closure-only pass never pages

    def test_malformed_merged_branch_closes_the_orphaned_job(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))  # crash window: never closed
        store.append_adjudication(
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=_epoch("2026-09-01T10:05:00Z"),
                decision="parse_error",
                chosen_option=None,
                pr_url=_PR_URL,
                merge_commit_sha=_MERGE_SHA,
                operator_note="no fence here",
            )
        )
        memo = "no fence here\n"
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=transport,
        )

        assert outcome.rows == []
        assert len(store.adjudications()) == 1
        assert store.open_job_for("RSI-A7", "TERMINAL") is None
        [got] = store.jobs()
        assert got.status == "done"
        assert transport.sent == []  # a re-page would burn the durable cap for nothing

    def test_withdrawn_branch_closes_the_orphaned_job(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))  # crash window: never closed
        pr = _pr(sha=None, closed_at="2026-09-02T08:00:00Z")
        store.append_adjudication(
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=_epoch("2026-09-02T08:00:00Z"),
                decision="withdrawn",
                chosen_option=None,
                pr_url=_PR_URL,
                merge_commit_sha=_PR_URL,
                operator_note="PR closed without merging.",
            )
        )
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(closed=[pr]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=transport,
        )

        assert outcome.rows == []
        assert len(store.adjudications()) == 1
        assert store.open_job_for("RSI-A7", "TERMINAL") is None
        [got] = store.jobs()
        assert got.status == "withdrawn"
        assert transport.sent == []


class TestStructuralGuards:
    def test_two_memo_files_in_one_pr_refused_loudly(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        pr = _pr(extra_files=[{"path": "docs/adjudications/RSI-A7/second.md", "additions": 1}])

        with pytest.raises(RuntimeError):
            poll_merged_adjudications(
                store,
                list_prs=_FakeListPrs(merged=[pr]),
                read_merged_memo=_FakeReadMergedMemo({}),
                transport=_FakeTransport(),
            )

    def test_pr_not_touching_adjudications_is_ignored(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        pr = {
            "number": 1,
            "url": "https://github.com/sibyl-o/sibyl/pull/1",
            "files": [{"path": "src/sibyl/monitoring/scoreboard.py", "additions": 1}],
            "body": "",
            "closedAt": "2026-09-01T00:00:00Z",
            "mergeCommit": {"oid": "aaa"},
        }
        result = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[pr]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        ).rows
        assert result == []

    def test_merged_pr_with_no_merge_commit_oid_raises_loudly(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        pr = _pr()
        pr["mergeCommit"] = {"oid": ""}
        with pytest.raises(RuntimeError):
            poll_merged_adjudications(
                store,
                list_prs=_FakeListPrs(merged=[pr]),
                read_merged_memo=_FakeReadMergedMemo({}),
                transport=_FakeTransport(),
            )

    def test_owner_repo_passed_to_read_merged_memo_looks_like_a_real_slug(
        self, tmp_path: Path
    ) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        memo = _memo_with_block(_filled_block())
        read_memo = _FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo})
        poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=read_memo,
            transport=_FakeTransport(),
        )
        [(owner_repo, path, sha)] = read_memo.calls
        assert "/" in owner_repo
        assert path == _MEMO_PATH
        assert sha == _MERGE_SHA


# ---------------------------------------------------------------------------
# make_real_list_prs / make_real_read_merged_memo — the production backings,
# exercised at the raw run_gh subprocess level (Task 8's convention).
# ---------------------------------------------------------------------------


class _FakeRunGh:
    def __init__(self, *, list_stdout: str = "[]", content_stdout: str = "") -> None:
        self.calls: list[list[str]] = []
        self.list_stdout = list_stdout
        self.content_stdout = content_stdout

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=self.list_stdout, stderr="")
        if argv[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(argv, 0, stdout=self.content_stdout, stderr="")
        raise AssertionError(f"unmodeled argv: {argv}")


class TestRealBackings:
    def test_make_real_list_prs_argv_and_parsing(self) -> None:
        rows = [{"number": 1, "url": "https://x/pull/1", "files": [], "body": "", "closedAt": None}]
        fake = _FakeRunGh(list_stdout=json.dumps(rows))
        list_prs = make_real_list_prs(fake)

        result = list_prs("merged")

        assert result == rows
        [call] = fake.calls
        assert call[:3] == ["gh", "pr", "list"]
        assert call[call.index("--state") + 1] == "merged"
        assert call[call.index("--json") + 1] == "number,url,mergeCommit,files,body,closedAt"

    def test_make_real_read_merged_memo_decodes_base64_content(self) -> None:
        # A long-enough memo that GitHub's real `contents` API actually
        # line-wraps its base64 (observed on this box: 60 chars/line, `\n`-
        # joined) — a short single-line fixture would never exercise the
        # docstring's "tolerates the embedded newlines" claim.
        text = "# Adjudication Memo\n\n" + ("hello world " * 40) + "\n"
        raw_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        wrapped_b64 = "\n".join(raw_b64[i : i + 60] for i in range(0, len(raw_b64), 60))
        assert "\n" in wrapped_b64, "test assumption: the fixture is long enough to wrap"
        doc = {"content": wrapped_b64, "encoding": "base64"}
        fake = _FakeRunGh(content_stdout=json.dumps(doc))
        read_memo = make_real_read_merged_memo(fake)

        result = read_memo("sibyl-o/sibyl", "docs/adjudications/RSI-A7/x.md", "deadbeef")

        assert result == text
        [call] = fake.calls
        assert call[0] == "gh"
        assert call[1] == "api"
        assert call[2] == "repos/sibyl-o/sibyl/contents/docs/adjudications/RSI-A7/x.md?ref=deadbeef"
