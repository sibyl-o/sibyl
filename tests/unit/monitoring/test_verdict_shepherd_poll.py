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
    """`gh pr list --state <state>`, modelled the way the REAL binary behaves.

    **`--state closed` INCLUDES merged PRs** — probed against the real repo
    with the real `gh`: 6/6 rows returned by `--state closed` came back
    `state: MERGED`. GitHub's state model makes "closed" the superset; only
    `--state open` is disjoint from it.

    The original double stored two DISJOINT lists
    (`{"merged": merged, "closed": closed}`), which is exactly why 251 green
    tests could not see CN-1: handing ONE merged PR to both passes — what
    production does on every single poll — was UNREPRESENTABLE in the fake. So
    `closed` is now built as the union GitHub actually returns, and any test
    that seeds `merged=[...]` automatically exercises the double-pass path.
    """

    def __init__(
        self,
        *,
        merged: list[dict[str, Any]] | None = None,
        closed: list[dict[str, Any]] | None = None,
    ) -> None:
        merged_rows = list(merged or [])
        closed_rows = list(closed or [])
        seen = {str(r.get("url")) for r in closed_rows}
        closed_rows.extend(r for r in merged_rows if str(r.get("url")) not in seen)
        self._rows = {"merged": merged_rows, "closed": closed_rows}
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

    def test_no_matching_job_is_skipped_never_raised(self, tmp_path: Path) -> None:
        """Panel F8, CN-2. This used to raise `RuntimeError` straight out of
        the poll, taking the withdrawn pass with it on every tick until the PR
        aged past `--limit 100`. A PR under `docs/adjudications/` with no
        shepherd job is a FOREIGN PR — most often the operator's own follow-up
        fix-PR, which `_page_parse_error`'s body explicitly asks them to open —
        so it is skipped with a log line and counted as `skipped`, never as an
        error (an error would exit 1 every tick for following the printed
        remedy)."""
        store = ShepherdStore(tmp_path)  # no job on record at all
        memo = "no fence here\n"

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo({(_MEMO_PATH, _MERGE_SHA): memo}),
            transport=_FakeTransport(),
        )

        assert outcome.rows == []
        assert outcome.skipped == 1
        assert outcome.errors == 0
        assert store.adjudications() == []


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

    def test_no_matching_job_is_skipped_never_raised(self, tmp_path: Path) -> None:
        """Panel F8, CN-2 — the withdrawn pass's twin of the merged pass's
        skip. Same reasoning; same non-error counter."""
        store = ShepherdStore(tmp_path)
        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(closed=[_pr(sha=None)]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )
        assert (outcome.rows, outcome.skipped, outcome.errors) == ([], 1, 0)
        assert store.adjudications() == []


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

        # Panel F8, CN-3: no second TERMINAL row — but no longer NO row. The
        # skip writes a durable non-terminal `conflict_ignored` row so the
        # event survives a failed send and repeat polls dedup on the ledger
        # rather than on job status.
        assert [r.decision for r in second.rows] == ["conflict_ignored"]
        assert second.rows[0].merge_commit_sha == self._MERGE_SHA_B
        assert second.conflict_pages == 1
        assert [a.decision for a in store.adjudications()] == [
            "adopt",
            "conflict_ignored",
        ]  # the FIRST terminal decision is still the only terminal one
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

        assert [r.decision for r in second.rows] == ["conflict_ignored"]
        assert second.conflict_pages == 1
        assert [a.decision for a in store.adjudications()] == ["adopt", "conflict_ignored"]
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
        # Panel F8, CN-3: the page was the ONLY carrier of this event, so a
        # refused transport erased it entirely. The row is written BEFORE the
        # send and does not depend on it.
        assert [r.decision for r in outcome.rows] == ["conflict_ignored"]
        assert "conflict_ignored" in {a.decision for a in store.adjudications()}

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
        # CN-3: the repeat poll is deduped by the durable
        # `(identity, merge_commit_sha)` row, not by job status — exactly one
        # `conflict_ignored` row exists no matter how many times we poll.
        assert [r.decision for r in first.rows] == ["conflict_ignored"]
        assert second.rows == []
        assert [a.decision for a in store.adjudications()].count("conflict_ignored") == 1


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
    def test_two_memo_files_in_one_pr_refused_loudly_but_contained(self, tmp_path: Path) -> None:
        """Still refused — never a guess at which file is "the real one" —
        but per-PR now (panel F8, CN-2): the refusal is an `errors` count that
        maps to exit 1, not an exception that ends the whole poll."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        pr = _pr(extra_files=[{"path": "docs/adjudications/RSI-A7/second.md", "additions": 1}])

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[pr]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )

        assert outcome.rows == []
        # Both passes see this PR (`--state closed` includes merged rows), but
        # the withdrawn pass drops it on the merge guard, so exactly one
        # error is reported, not two.
        assert (outcome.errors, outcome.skipped) == (1, 0)
        assert store.adjudications() == []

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

    def test_merged_pr_with_no_merge_commit_oid_is_an_error_not_a_wedge(
        self, tmp_path: Path
    ) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        pr = _pr()
        pr["mergeCommit"] = {"oid": ""}
        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[pr]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )
        assert (outcome.rows, outcome.errors) == ([], 1)
        # A PR carrying a `mergeCommit` key is MERGED whatever its oid says,
        # so the withdrawn pass must not "rescue" it into a withdrawn row.
        assert store.adjudications() == []
        assert [j.status for j in store.jobs()] == ["open"]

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
# Panel F8 — CN-1/CN-2/CN-3/CN-4. Every test in this section exists because a
# 251-green suite could not see the defect it pins.
# ---------------------------------------------------------------------------


class TestMergedPrIsNeverTreatedAsWithdrawn:
    """CN-1 (Critical). `gh pr list --state closed` INCLUDES merged PRs (real
    binary, real repo: 6/6 rows `state: MERGED`), so `poll_merged_adjudications`
    hands the SAME PR to `_poll_merged` and then to `_poll_withdrawn` on every
    single poll. The two dedup namespaces cannot see each other by construction
    — merged rows key on the merge `oid`, withdrawn rows key on the `pr_url` —
    so `_already_recorded` never catches it, and two branches fell through and
    appended a TERMINAL `withdrawn` row asserting "PR closed without merging."
    about a PR that MERGED.

    These tests only bite because `_FakeListPrs` now models that overlap; the
    old disjoint double made the bug unrepresentable.
    """

    def test_a_parse_error_pr_gets_the_merged_outcome_and_nothing_else(
        self, tmp_path: Path
    ) -> None:
        """THE regression test for the wave. `parse_error` is deliberately
        NOT terminal, so the identity stays out of `adjudicated_identities()`
        — which is exactly what let the withdrawn pass write a terminal
        `withdrawn` row over it and kill the design's own documented remedy
        ("a corrected memo must be able to re-enter eligibility").

        One merged PR, both passes, in ONE call: the outcome must be
        byte-for-byte the merged pass's outcome alone."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo(
                {(_MEMO_PATH, _MERGE_SHA): _memo_with_block("no fence at all\n")}
            ),
            transport=transport,
        )

        assert [r.decision for r in outcome.rows] == ["parse_error"]
        rows = store.adjudications()
        assert [r.decision for r in rows] == ["parse_error"]
        assert "withdrawn" not in {r.decision for r in rows}
        # The job folds to "done" (merged), never regressing to "withdrawn".
        assert [j.status for j in store.jobs()] == ["done"]
        # ONE page — the parse-error one. A second (conflict) page would mean
        # the withdrawn pass also processed this PR.
        assert len(transport.sent) == 1
        assert "could not be parsed" in transport.sent[0][0]
        # And the whole point: the identity is still re-eligible, so the
        # operator's corrected memo can land.
        assert _IDENTITY not in store.adjudicated_identities()
        assert (
            eligible(
                [
                    _v(
                        **dict(
                            zip(
                                ("run", "attempt", "kind", "content_sha256"), _IDENTITY, strict=True
                            )
                        )
                    )
                ],
                store=store,
                allowlist=None,
            )
            != []
        )

    def test_a_coalesced_second_identity_gets_no_withdrawn_row(self, tmp_path: Path) -> None:
        """The other CN-1 branch: only `parsed.identity` gets a merged row, so
        a SECOND identity coalesced onto the same PR was not in
        `adjudicated_identities()` either — and collected a false terminal
        `withdrawn` row, permanently excluding a question nobody answered."""
        other = ("rsi_run4_a7", "-", "outcome", "e" * 64)
        store = ShepherdStore(tmp_path)
        store.append_job(_job(identity=_IDENTITY, status="open"))
        store.append_job(_job(identity=other, status="open"))

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo(
                {(_MEMO_PATH, _MERGE_SHA): _memo_with_block(_filled_block())}
            ),
            transport=_FakeTransport(),
        )

        assert [r.decision for r in outcome.rows] == ["adopt"]
        assert {r.identity for r in store.adjudications()} == {_IDENTITY}
        assert other not in store.adjudicated_identities()
        assert {j.status for j in store.jobs()} == {"done"}

    def test_a_genuinely_unmerged_pr_still_withdraws(self, tmp_path: Path) -> None:
        """The merge guard must be a MERGE guard, not a "skip the closed pass"
        guard — a real closed-without-merging PR still produces its withdrawn
        row."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(closed=[_pr(sha=None)]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )

        assert [r.decision for r in outcome.rows] == ["withdrawn"]
        assert [j.status for j in store.jobs()] == ["withdrawn"]

    def test_a_valid_merged_pr_is_not_double_processed(self, tmp_path: Path) -> None:
        """The happy path through both passes: one adopt row, one job closure,
        no page at all."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="open"))
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo(
                {(_MEMO_PATH, _MERGE_SHA): _memo_with_block(_filled_block())}
            ),
            transport=transport,
        )

        assert [r.decision for r in outcome.rows] == ["adopt"]
        assert len(store.adjudications()) == 1
        assert transport.sent == []
        assert outcome.conflict_pages == 0


class TestOneBadPrDoesNotWedgeThePoll:
    """CN-2 (Critical). Five uncaught `raise` sites sat inside the per-PR
    loops, and `poll_merged_adjudications` runs the two passes sequentially
    with no guard — so a raise in the merged pass meant the withdrawn pass
    never ran AT ALL, on every tick, until the offending PR aged past
    `--limit 100`."""

    _GOOD_URL = "https://github.com/sibyl-o/sibyl/pull/9500"
    _GOOD_PATH = "docs/adjudications/RSI-A7/ffff0000.md"
    _GOOD_SHA = "0123456789abcdef"
    # A second identity for the shepherd-owned "bad" PR: the store folds job
    # snapshots by identity, so a job for `_PR_URL` under `_IDENTITY` would
    # replace the good job's fold instead of sitting beside it.
    _BAD_IDENTITY = _IDENTITY[:3] + ("b" * 64,)

    def test_a_foreign_fix_pr_does_not_stop_the_real_one(self, tmp_path: Path) -> None:
        """E4's scenario, which the component INVITES: `_page_parse_error`'s
        body tells the operator to "fix it in a follow-up PR touching the same
        file", and that human PR has no shepherd job."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=self._GOOD_URL, status="open"))
        foreign = _pr(url=_PR_URL, path=_MEMO_PATH, sha=_MERGE_SHA)
        good = _pr(url=self._GOOD_URL, path=self._GOOD_PATH, sha=self._GOOD_SHA)

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[foreign, good]),
            read_merged_memo=_FakeReadMergedMemo(
                {
                    (_MEMO_PATH, _MERGE_SHA): _memo_with_block(_filled_block()),
                    (self._GOOD_PATH, self._GOOD_SHA): _memo_with_block(_filled_block()),
                }
            ),
            transport=_FakeTransport(),
        )

        # The foreign PR carries a VALID block for an identity it has no job
        # for; that is the design's self-contained-memo property, so it is
        # recorded — and either way it must not stop `good`.
        assert self._GOOD_URL in {r.pr_url for r in outcome.rows}
        assert outcome.errors == 0

    def test_a_raising_pr_is_contained_and_the_next_pr_still_runs(self, tmp_path: Path) -> None:
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=self._GOOD_URL, status="open"))
        # The shepherd's OWN PR (it has a job) grew a second memo file ->
        # `_only_memo_path` refuses (loudly): the memo path is the identity
        # carrier, so guessing which file is "the real one" is never allowed.
        store.append_job(_job(pr_url=_PR_URL, identity=self._BAD_IDENTITY, status="open"))
        bad = _pr(
            url=_PR_URL,
            path=_MEMO_PATH,
            extra_files=[{"path": "docs/adjudications/RSI-A7/second.md", "additions": 1}],
        )
        good = _pr(url=self._GOOD_URL, path=self._GOOD_PATH, sha=self._GOOD_SHA)

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[bad, good]),
            read_merged_memo=_FakeReadMergedMemo(
                {(self._GOOD_PATH, self._GOOD_SHA): _memo_with_block(_filled_block())}
            ),
            transport=_FakeTransport(),
        )

        assert [r.decision for r in outcome.rows] == ["adopt"]
        assert outcome.errors == 1
        assert {j.pr_url: j.status for j in store.jobs()} == {
            _PR_URL: "open",
            self._GOOD_URL: "done",
        }

    def test_a_foreign_multi_file_pr_is_skipped_not_an_error(self, tmp_path: Path) -> None:
        """gmk, 2026-09-02 12:00 -> 09-07: PR #2094 (a human's VS-10 trial
        record) bundled a README plus four JSON artifacts under
        docs/adjudications/vs10/. `_only_memo_path`'s exactly-one refusal ran
        BEFORE the has-a-job check, so a PR the shepherd never drafted counted
        as `errors` -> exit 1 and one OnFailure page per 15-minute tick, 472
        times. A multi-file PR with NO shepherd job is foreign: skipped, like
        every other jobless PR under the prefix. The refusal stays loud only
        for PRs the shepherd owns (previous test)."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=self._GOOD_URL, status="open"))
        foreign = _pr(
            url=_PR_URL,
            path="docs/adjudications/vs10/README.md",
            extra_files=[
                {"path": "docs/adjudications/vs10/aa_report.json", "additions": 1},
                {"path": "docs/adjudications/vs10/manifest.json", "additions": 1},
            ],
        )
        good = _pr(url=self._GOOD_URL, path=self._GOOD_PATH, sha=self._GOOD_SHA)
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[foreign, good]),
            read_merged_memo=_FakeReadMergedMemo(
                {(self._GOOD_PATH, self._GOOD_SHA): _memo_with_block(_filled_block())}
            ),
            transport=transport,
        )

        assert [r.decision for r in outcome.rows] == ["adopt"]
        assert outcome.errors == 0
        assert outcome.skipped == 1
        assert [j.status for j in store.jobs()] == ["done"]
        assert transport.sent == []  # a skip never pages

    def test_a_foreign_multi_file_pr_closed_unmerged_is_skipped_too(self, tmp_path: Path) -> None:
        """The withdrawn pass takes the same ownership-gated path: a closed,
        never-merged human PR that bundled several files under the prefix is
        skipped, not counted as breakage."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=self._GOOD_URL, status="open"))
        foreign = _pr(
            url=_PR_URL,
            path="docs/adjudications/vs10/README.md",
            sha=None,
            extra_files=[{"path": "docs/adjudications/vs10/manifest.json", "additions": 1}],
        )
        withdrawn = _pr(url=self._GOOD_URL, path=self._GOOD_PATH, sha=None)
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[], closed=[foreign, withdrawn]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=transport,
        )

        assert [r.decision for r in outcome.rows] == ["withdrawn"]
        assert outcome.errors == 0
        assert outcome.skipped == 1
        assert {j.pr_url: j.status for j in store.jobs()} == {self._GOOD_URL: "withdrawn"}
        assert transport.sent == []

    def test_an_owned_multi_file_pr_closed_unmerged_is_still_an_error(self, tmp_path: Path) -> None:
        """Symmetry pin for the withdrawn pass: shepherd-owned + several memo
        files is breakage there too (the merged twin is
        `test_a_raising_pr_is_contained_and_the_next_pr_still_runs`)."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=self._GOOD_URL, status="open"))
        store.append_job(_job(pr_url=_PR_URL, identity=self._BAD_IDENTITY, status="open"))
        bad = _pr(
            url=_PR_URL,
            path=_MEMO_PATH,
            sha=None,
            extra_files=[{"path": "docs/adjudications/RSI-A7/second.md", "additions": 1}],
        )
        withdrawn = _pr(url=self._GOOD_URL, path=self._GOOD_PATH, sha=None)

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[], closed=[bad, withdrawn]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )

        assert [r.decision for r in outcome.rows] == ["withdrawn"]
        assert outcome.errors == 1
        assert {j.pr_url: j.status for j in store.jobs()} == {
            _PR_URL: "open",
            self._GOOD_URL: "withdrawn",
        }

    def test_a_jobless_single_file_pr_with_a_non_memo_path_is_skipped(self, tmp_path: Path) -> None:
        """Panel 2026-09-07 (Grok/DeepSeek/OpenAI): the same outage with a
        different trigger — a human PR touching ONE file under the prefix that
        is not a memo (a README at the prefix root, a JSON artifact at memo
        depth) used to reach `_campaign_from_memo_path` / `read_merged_memo`
        before any ownership check and raise → errors → exit 1 per tick."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=self._GOOD_URL, status="open"))
        root_readme = _pr(url=_PR_URL, path="docs/adjudications/README.md")
        json_artifact = _pr(
            url="https://github.com/sibyl-o/sibyl/pull/9002",
            number=9002,
            path="docs/adjudications/vs10/manifest.json",
        )
        good = _pr(url=self._GOOD_URL, path=self._GOOD_PATH, sha=self._GOOD_SHA)
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[root_readme, json_artifact, good]),
            read_merged_memo=_FakeReadMergedMemo(
                {(self._GOOD_PATH, self._GOOD_SHA): _memo_with_block(_filled_block())}
            ),
            transport=transport,
        )

        assert [r.decision for r in outcome.rows] == ["adopt"]
        assert outcome.errors == 0
        assert outcome.skipped == 2
        assert transport.sent == []

    def test_an_owned_single_file_pr_with_a_non_memo_path_is_still_an_error(
        self, tmp_path: Path
    ) -> None:
        # The shepherd never drafts a README at the prefix root: if a job names
        # such a PR, something is wrong with the shepherd, and that stays loud.
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=_PR_URL, identity=self._BAD_IDENTITY, status="open"))
        owned_bad = _pr(url=_PR_URL, path="docs/adjudications/README.md")

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[owned_bad]),
            # A VALID block behind the bad path: if the path check were dropped
            # the poll would record a row, so `rows == []` pins the refusal
            # itself, not a downstream read failure (round-2 panel).
            read_merged_memo=_FakeReadMergedMemo(
                {
                    ("docs/adjudications/README.md", _MERGE_SHA): _memo_with_block(
                        _filled_block(identity=self._BAD_IDENTITY)
                    )
                }
            ),
            transport=_FakeTransport(),
        )

        assert outcome.rows == []
        assert outcome.errors == 1
        assert outcome.skipped == 0

    def test_an_owned_multi_file_pr_stops_paging_once_its_identity_is_adjudicated(
        self, tmp_path: Path
    ) -> None:
        """Panel 2026-09-07 (Gemini): owned + multi-file raised on every tick
        with no way to acknowledge it — the operator cannot un-merge, and a
        ledger row did not silence it. The ack IS the printed remedy: answer
        the question in a follow-up PR. Once every identity the broken draft
        carried has a terminal adjudication, the draft is superseded and
        skipped."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=_PR_URL, identity=self._BAD_IDENTITY, status="open"))
        bad = _pr(
            url=_PR_URL,
            path=_MEMO_PATH,
            extra_files=[{"path": "docs/adjudications/RSI-A7/second.md", "additions": 1}],
        )
        # Before the answer: loud.
        before = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[bad]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )
        assert before.errors == 1 and before.skipped == 0

        store.append_adjudication(
            Adjudication(
                identity=self._BAD_IDENTITY,
                campaign="RSI-A7",
                decided_at=_epoch("2026-09-07T10:00:00Z"),
                decision="adopt",
                chosen_option="option-1",
                pr_url="https://github.com/sibyl-o/sibyl/pull/9777",
                merge_commit_sha="feedfacefeedface",
                operator_note="answered in the follow-up PR",
            )
        )
        # After the answer: superseded, quiet.
        after = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[bad]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )
        assert after.errors == 0 and after.skipped == 1

    def test_an_owned_multi_file_pr_stays_loud_until_EVERY_identity_it_carries_is_answered(
        self, tmp_path: Path
    ) -> None:
        """Round-2 panel: one identity cannot tell `all(...)` from `any(...)`.
        A coalesced draft carrying two identities is still breakage while one
        of them is unanswered; it goes quiet only when both are."""
        second = _IDENTITY[:3] + ("c" * 64,)
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=_PR_URL, identity=self._BAD_IDENTITY, status="open"))
        store.append_job(_job(pr_url=_PR_URL, identity=second, status="open"))
        bad = _pr(
            url=_PR_URL,
            path=_MEMO_PATH,
            extra_files=[{"path": "docs/adjudications/RSI-A7/second.md", "additions": 1}],
        )

        def _answer(identity: tuple[str, str, str, str], sha: str) -> None:
            store.append_adjudication(
                Adjudication(
                    identity=identity,
                    campaign="RSI-A7",
                    decided_at=_epoch("2026-09-07T10:00:00Z"),
                    decision="adopt",
                    chosen_option="option-1",
                    pr_url=f"https://github.com/sibyl-o/sibyl/pull/{sha[:4]}",
                    merge_commit_sha=sha,
                    operator_note="answered in a follow-up PR",
                )
            )

        def _poll():
            return poll_merged_adjudications(
                store,
                list_prs=_FakeListPrs(merged=[bad]),
                read_merged_memo=_FakeReadMergedMemo({}),
                transport=_FakeTransport(),
            )

        _answer(self._BAD_IDENTITY, "1111aaaa1111aaaa")
        half = _poll()
        assert half.errors == 1 and half.skipped == 0  # one of two answered: still loud

        _answer(second, "2222bbbb2222bbbb")
        done = _poll()
        assert done.errors == 0 and done.skipped == 1

    def test_the_withdrawn_pass_still_runs_after_a_merged_pass_failure(
        self, tmp_path: Path
    ) -> None:
        """The compounding half of CN-2: a raise in the merged pass used to
        skip the withdrawn pass entirely."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(pr_url=self._GOOD_URL, status="open"))
        # Shepherd-owned (has a job) so the two-memo refusal still raises.
        store.append_job(_job(pr_url=_PR_URL, identity=self._BAD_IDENTITY, status="open"))
        bad = _pr(
            url=_PR_URL,
            path=_MEMO_PATH,
            extra_files=[{"path": "docs/adjudications/RSI-A7/second.md", "additions": 1}],
        )
        withdrawn = _pr(url=self._GOOD_URL, path=self._GOOD_PATH, sha=None)

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[bad], closed=[withdrawn]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )

        assert [r.decision for r in outcome.rows] == ["withdrawn"]
        assert outcome.errors == 1


class TestConflictSkipIsDurable:
    """CN-3. The conflict skip was deduped on `primary.status != "open"`,
    which conflates "already paged for this conflict" with "closed by some
    OTHER path" — so a REAL merged operator decision arriving on an
    already-closed job was `continue`d with no row, no page and no trace."""

    def test_a_real_decision_on_a_closed_job_still_surfaces(self, tmp_path: Path) -> None:
        """Reopen-then-merge of an accidentally-closed PR: the job is already
        "withdrawn" and the identity already carries that terminal row, so the
        merged decision hits the conflict branch with a NON-open job — the
        exact state the old status-based skip discarded silently."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="withdrawn"))
        store.append_adjudication(
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=1.0,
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
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo(
                {(_MEMO_PATH, _MERGE_SHA): _memo_with_block(_filled_block())}
            ),
            transport=transport,
        )

        assert [r.decision for r in outcome.rows] == ["conflict_ignored"]
        assert outcome.conflict_pages == 1
        assert len(transport.sent) == 1
        # First-wins is still absolute: the terminal decision on record is
        # the ORIGINAL one, never the second answer.
        assert [
            a.decision for a in store.adjudications() if a.decision in {"withdrawn", "adopt"}
        ] == ["withdrawn"]

    def test_a_repeat_poll_never_regresses_a_done_job_to_withdrawn(self, tmp_path: Path) -> None:
        """CN-1's defensive half. The withdrawn pass keys its dedup on
        `pr_url`, which is now also the `conflict_ignored` row's key — so a
        repeat poll of a closed PR whose job the conflict branch already
        closed "done" reaches `_close_job(..., "withdrawn")`. A job reaches
        "done" only because a PR MERGED, and nothing afterwards can unmerge
        it, so folding that in would rewrite the job's story into a factual
        lie on an append-only ledger."""
        store = ShepherdStore(tmp_path)
        store.append_job(_job(status="done"))
        store.append_adjudication(
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=1.0,
                decision="conflict_ignored",
                chosen_option=None,
                pr_url=_PR_URL,
                merge_commit_sha=_PR_URL,
                operator_note="",
            )
        )

        poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(closed=[_pr(sha=None)]),
            read_merged_memo=_FakeReadMergedMemo({}),
            transport=_FakeTransport(),
        )

        assert [j.status for j in store.jobs()] == ["done"]

    def test_the_conflict_row_never_closes_the_identity(self, tmp_path: Path) -> None:
        """`conflict_ignored` is deliberately absent from EXCLUDING_DECISIONS:
        it records a dropped answer, never a decision."""
        store = ShepherdStore(tmp_path)
        store.append_adjudication(
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=1.0,
                decision="conflict_ignored",
                chosen_option=None,
                pr_url=_PR_URL,
                merge_commit_sha="sha-x",
                operator_note="",
            )
        )
        assert store.adjudicated_identities() == set()


class TestBlockIdentityMustBelongToThisPr:
    """CN-4. The valid branch recorded whatever identity the memo TEXT named
    and then closed THIS PR's jobs — so an operator adjudicating two draft PRs
    in one sitting and pasting B's block into A's memo recorded a terminal
    decision for B with A's PR/sha as provenance, permanently, and closed A
    "done" with no row of its own."""

    def test_a_foreign_identity_downgrades_to_parse_error(self, tmp_path: Path) -> None:
        other = ("rsi_run4_a7", "-", "outcome", "e" * 64)
        store = ShepherdStore(tmp_path)
        store.append_job(_job(identity=_IDENTITY, status="open"))
        transport = _FakeTransport()

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo(
                {(_MEMO_PATH, _MERGE_SHA): _memo_with_block(_filled_block(identity=other))}
            ),
            transport=transport,
        )

        [row] = outcome.rows
        assert row.decision == "parse_error"
        # Identity comes from the JOB on the recoverable branch, never from
        # the block that could not be bound.
        assert row.identity == _IDENTITY
        assert other not in store.adjudicated_identities()
        # `parse_error` is not terminal, so the operator can still fix it.
        assert _IDENTITY not in store.adjudicated_identities()
        assert len(transport.sent) == 1
        assert "could not be parsed" in transport.sent[0][0]

    def test_a_pr_with_no_jobs_still_records_its_self_contained_block(self, tmp_path: Path) -> None:
        """The check is scoped to PRs that HAVE jobs. A PR with none is the
        operator's own follow-up fix-PR, whose block is the only identity
        there is — the design's "the memo file is a complete record with no
        side channel" property, which CN-4 must not break."""
        store = ShepherdStore(tmp_path)

        outcome = poll_merged_adjudications(
            store,
            list_prs=_FakeListPrs(merged=[_pr()]),
            read_merged_memo=_FakeReadMergedMemo(
                {(_MEMO_PATH, _MERGE_SHA): _memo_with_block(_filled_block())}
            ),
            transport=_FakeTransport(),
        )

        assert [r.decision for r in outcome.rows] == ["adopt"]
        assert [r.identity for r in outcome.rows] == [_IDENTITY]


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
