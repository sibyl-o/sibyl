"""Task 10a: `verdict_shepherd.tick` — the integration keystone.

One tick composes, in this pinned order: the single-runner lock, the merged-PR
poll (**WRITER FIRST**), eligibility, per-`(campaign, outcome)` refresh, AT MOST
ONE draft->PR->job->page, and the 24h repage sweep.

Two things this file exists to discriminate, neither of which any earlier
task's suite could see:

* **Writer-first.** A merge landing since the previous tick must close its job
  BEFORE eligibility is computed, or the next verdict of the same
  `(campaign, outcome)` gets folded onto an already-decided question instead of
  opening its own PR. `TestWriterFirst` builds exactly that race and asserts on
  BOTH the observable outcome (`prs=1`, not `refreshed=1`) and the raw ordering
  of the two writes in one shared recorder.
* **Ruling 14 carry (task-9 review Important #2).** `parse_errors` is populated
  from `poll_merged_adjudications`' returned rows, and a nonzero count is a
  DETECTION even when the page that would normally accompany it was silently
  skipped because the identity's durable ≤2-page cap was already spent.

Fakes model the real seams' shapes: `run_git`/`run_gh` are `subprocess.run`-
shaped (`argv[0]` is the real binary name; `gh pr list --json url` returns a
JSON array of `{"url": ...}`; `gh pr create` prints the URL on its last stdout
line), `list_prs`/`read_merged_memo` return already-marshaled Python values
(matching task 9's higher-level seam), `invoke` returns a real
`sibyl.claude_cli._CliResponse`, and the transport is the
`send(headline, body) -> bool` protocol `TelegramTransport` implements.
"""

from __future__ import annotations

import ast
import fcntl
import importlib
import json
import os
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from sibyl.claude_cli import _CliResponse, _CliTextBlock
from sibyl.monitoring import verdict_shepherd as vs
from sibyl.monitoring.shepherd_memo import DECISION_FENCE
from sibyl.monitoring.shepherd_pack import PACK_BYTE_BUDGET
from sibyl.monitoring.shepherd_store import (
    PILOT_IDENTITIES,
    Adjudication,
    ShepherdJob,
    ShepherdStore,
)
from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_shepherd import TickStats, pending_summary, tick
from sibyl.monitoring.verdict_store import VerdictStore

_IDENTITY = PILOT_IDENTITIES["a7"]
_PR_URL = "https://github.com/sibyl-o/sibyl/pull/9001"
_NEW_PR_URL = "https://github.com/sibyl-o/sibyl/pull/9101"

#: The two governing pre-registration docs `shepherd_pack.CAMPAIGN_DOCS`
#: pins for RSI-A7. Seeded as small stand-ins under a tmp `root` so this
#: suite is hermetic (the real docs are ~150 KB and would make every pack
#: assertion a function of unrelated doc edits).
_A7_DOCS = (
    "docs/preregistration/2026-08-07-rsi-kernel-v1.1.md",
    "docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md",
)

_ARTIFACT = "data/research/rsi_run4_a7/derivation_report.json"

#: Pinned clock. `_VERDICT_AT` is what the collector stamped into
#: `verdicts.log`; `_NOW` is the tick's own `now`. The difference IS
#: `TickStats.max_stage_latency_s` on the happy path.
_VERDICT_AT = 1_000_000.0
_NOW = 1_000_500.0
_STAGE_LATENCY_S = 500.0


# ---------------------------------------------------------------------------
# fixtures / builders
# ---------------------------------------------------------------------------


def _seed_repo(root: Path, *, artifact: str = _ARTIFACT) -> None:
    """Everything `shepherd_pack.assemble` reads: the campaign's governing
    docs plus the verdict's own artifact JSON."""
    for rel in _A7_DOCS:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {Path(rel).name}\n\nstand-in pre-registration text.\n")
    a = root / artifact
    a.parent.mkdir(parents=True, exist_ok=True)
    a.write_text(json.dumps({"verdict": "terminal", "detail": "seal=abc"}) + "\n")


def _v(**kw: object) -> Verdict:
    base: dict[str, object] = dict(
        source=_ARTIFACT,
        run=_IDENTITY[0],
        attempt=_IDENTITY[1],
        kind=_IDENTITY[2],
        outcome="TERMINAL",
        actionable=True,
        headline="derivation TERMINAL — terminal_non_powerable",
        content_sha256=_IDENTITY[3],
        provenance={"base_seed": 20260828},
    )
    base.update(kw)
    return Verdict(**base)  # type: ignore[arg-type]


def _seed_verdict(store_dir: Path, v: Verdict, *, at: float = _VERDICT_AT) -> None:
    VerdictStore(store_dir / "verdicts.log", store_dir / "acks.log").append_verdict(v, at=at)


def _seed_ack(store_dir: Path, v: Verdict, *, at: float = _VERDICT_AT) -> None:
    VerdictStore(store_dir / "verdicts.log", store_dir / "acks.log").append_ack(v, at=at)


def _job(**kw: object) -> ShepherdJob:
    base: dict[str, object] = dict(
        identity=_IDENTITY,
        campaign="RSI-A7",
        outcome="TERMINAL",
        pr_url=_PR_URL,
        created_at=_VERDICT_AT,
        paged_at=None,
        repaged_at=None,
        status="open",
    )
    base.update(kw)
    return ShepherdJob(**base)  # type: ignore[arg-type]


class _Recorder:
    """ONE ordered event log shared by every injected seam — the only way to
    assert that the adjudication write happened strictly BEFORE `gh pr
    create` (two different fakes, one timeline)."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def note(self, event: str) -> None:
        self.events.append(event)

    def index(self, event: str) -> int:
        assert event in self.events, f"{event!r} never happened; saw {self.events}"
        return self.events.index(event)


class _FakeRunner:
    """`subprocess.run`-shaped `run_git`/`run_gh`. Handles every argv the
    tick's collaborators emit; `argv[0]` is always the real binary name."""

    def __init__(
        self,
        recorder: _Recorder,
        *,
        existing_pr: str | None = None,
        create_url: str = _NEW_PR_URL,
        fail_prefix: tuple[str, ...] | None = None,
    ) -> None:
        self.recorder = recorder
        self.calls: list[list[str]] = []
        self.existing_pr = existing_pr
        self.create_url = create_url
        self.fail_prefix = fail_prefix

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        head = " ".join(argv[:3])
        self.recorder.note(head)
        if self.fail_prefix is not None and argv[: len(self.fail_prefix)] == list(self.fail_prefix):
            return subprocess.CompletedProcess(argv, 1, "", "injected failure")
        if argv[:4] == ["gh", "pr", "list", "--head"]:
            rows = [{"url": self.existing_pr}] if self.existing_pr else []
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
        if argv[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(argv, 0, "a" * 40 + "\n", "")
        if argv[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(
                argv, 0, f"Creating draft pull request\n{self.create_url}\n", ""
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    def argvs_starting(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


class _FakeTransport:
    """`TelegramTransport.send(headline, body) -> bool`."""

    def __init__(self, recorder: _Recorder, *, ok: bool = True) -> None:
        self.recorder = recorder
        self.ok = ok
        self.sent: list[tuple[str, str]] = []

    def send(self, headline: str, body: str) -> bool:
        self.sent.append((headline, body))
        self.recorder.note("telegram send")
        return self.ok


class _FakeListPrs:
    """`--state closed` INCLUDES merged rows on the real binary (panel F8,
    CN-1) — the same correction `test_verdict_shepherd_poll.py`'s double
    carries, made here too so the tick exercises the real double-pass shape."""

    def __init__(
        self,
        recorder: _Recorder,
        *,
        merged: list[dict[str, Any]] | None = None,
        closed: list[dict[str, Any]] | None = None,
    ) -> None:
        self.recorder = recorder
        merged_rows = list(merged or [])
        closed_rows = list(closed or [])
        seen = {str(r.get("url")) for r in closed_rows}
        closed_rows.extend(r for r in merged_rows if str(r.get("url")) not in seen)
        self._rows = {"merged": merged_rows, "closed": closed_rows}
        self.calls: list[str] = []

    def __call__(self, state: str) -> list[dict[str, Any]]:
        self.calls.append(state)
        self.recorder.note(f"gh pr list --state {state}")
        return self._rows[state]


class _FakeReadMergedMemo:
    def __init__(self, text_by_path_sha: dict[tuple[str, str], str]) -> None:
        self._text = text_by_path_sha
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, owner_repo: str, path: str, sha: str) -> str:
        self.calls.append((owner_repo, path, sha))
        return self._text[(path, sha)]


def _option_block(option_id: str, title: str) -> str:
    return (
        f"## Option ({option_id}): {title}\n"
        "\n"
        "```diff\n"
        "- old\n"
        "+ new\n"
        "```\n"
        "\n"
        "**§9 status:** forward-only; appended after filing, never in-place.\n"
        "\n"
    )


def _memo_from_prompt(prompt: str, *, model: str = "claude-sonnet-5") -> str:
    """A lint-clean memo carrying THIS prompt's own identity block, extracted
    from the prompt the tick actually handed the drafting seam — never a
    hand-typed identity that could silently drift from the pack."""
    start = prompt.index(DECISION_FENCE)
    close = prompt.index("\n```", start + len(DECISION_FENCE))
    block = prompt[start : close + len("\n```")]
    return (
        "## Fired Criterion\n\nThe registered stop criterion, quoted verbatim.\n"
        "**Measured:** 0.05\n**Registered bar:** 0.03\n\n"
        "## Failure Analysis\n\nWhat the numbers exclude and leave open.\n\n"
        + _option_block("option-1", "Do nothing further")
        + _option_block("option-2", "File a forward-only amendment")
        + "## Consequences\n\n| power | bias budget | precedent | cost |\n"
        "|---|---|---|---|\n| low | none | none | low |\n\n"
        "## Recommendation\n\nNo binding recommendation; operator decides.\n\n"
        f"**Drafted-by:** {model}\n\n"
        f"{block}\n"
    )


class _FakeInvoke:
    """Stands in for `ClaudeCliClient.messages.create(...)`, returning the
    REAL `_CliResponse`/`_CliTextBlock` dataclasses (T7's convention)."""

    def __init__(self, recorder: _Recorder, *, broken: bool = False) -> None:
        self.recorder = recorder
        self.broken = broken
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> _CliResponse:
        self.prompts.append(prompt)
        self.recorder.note("claude draft")
        memo = _memo_from_prompt(prompt)
        if self.broken:
            # Drop one Option heading: 2-4 required, so `lint_memo` fails and
            # `draft_memo` raises `MemoLintError` after its single retry.
            memo = memo.replace(_option_block("option-2", "File a forward-only amendment"), "")
        return _CliResponse(content=[_CliTextBlock(text=memo)], model="claude-sonnet-5")


def _filled_block(
    *,
    identity: tuple[str, str, str, str],
    decision: str = "adopt",
    chosen_option: str = "option-1",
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
        f"operator_note: going with option 1\n"
        f"decided_at: {decided_at}\n"
        "```\n"
    )


def _merged_memo(block: str) -> str:
    """A merged memo file the poll can really parse. The `## Option
    (option-1)` heading is load-bearing: `parse_decision_block` refuses a
    non-blank `chosen_option` that is not among the memo's own option ids,
    so a bare "prose + block" fixture would silently come back as a
    `parse_error` row and quietly weaken every assertion built on it."""
    return (
        "# Adjudication Memo — RSI-A7\n\n## Option (option-1): Do the thing\n\nprose.\n\n" + block
    )


def _merged_pr(
    *,
    url: str = _PR_URL,
    path: str,
    sha: str = "deadbeefcafe1234",
    closed_at: str = "2026-09-01T10:05:00Z",
) -> dict[str, Any]:
    return {
        "number": 9001,
        "url": url,
        "files": [{"path": path, "additions": 1, "deletions": 0, "changeType": "ADDED"}],
        "body": "",
        "closedAt": closed_at,
        "mergeCommit": {"oid": sha},
    }


def _tick(
    root: Path,
    store_dir: Path,
    *,
    recorder: _Recorder,
    runner: _FakeRunner | None = None,
    transport: _FakeTransport | None = None,
    list_prs: _FakeListPrs | None = None,
    read_merged_memo: _FakeReadMergedMemo | None = None,
    invoke: _FakeInvoke | None = None,
    allowlist: set[tuple[str, str, str, str]] | None = None,
    now: float = _NOW,
) -> TickStats:
    runner = runner or _FakeRunner(recorder)
    return tick(
        root,
        store_dir,
        allowlist=allowlist,
        now=now,
        transport=transport or _FakeTransport(recorder),  # type: ignore[arg-type]
        list_prs=list_prs or _FakeListPrs(recorder),
        read_merged_memo=read_merged_memo or _FakeReadMergedMemo({}),
        run_git=runner,
        run_gh=runner,
        invoke=invoke or _FakeInvoke(recorder),
    )


# ---------------------------------------------------------------------------


class TestHappyPath:
    def test_one_eligible_terminal_verdict_stages_a_pr_and_pages(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        runner = _FakeRunner(recorder)
        transport = _FakeTransport(recorder)

        stats = _tick(root, store_dir, recorder=recorder, runner=runner, transport=transport)

        assert stats == TickStats(
            polled_rows=0,
            eligible=1,
            prs=1,
            refreshed=0,
            pages=1,
            repages=0,
            parse_errors=0,
            errors=0,
            max_stage_latency_s=_STAGE_LATENCY_S,
        )
        assert len(runner.argvs_starting("gh", "pr", "create")) == 1
        assert len(transport.sent) == 1

    def test_the_job_row_is_written_open_with_the_created_pr_url(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()

        _tick(root, store_dir, recorder=recorder)

        jobs = ShepherdStore(store_dir).jobs()
        assert len(jobs) == 1
        assert jobs[0].identity == _IDENTITY
        assert jobs[0].campaign == "RSI-A7"
        assert jobs[0].outcome == "TERMINAL"
        assert jobs[0].pr_url == _NEW_PR_URL
        assert jobs[0].status == "open"
        assert jobs[0].created_at == _NOW
        assert jobs[0].paged_at == _NOW, "a confirmed page must be stamped in the store"
        assert jobs[0].repaged_at is None

    def test_a_failed_page_is_not_counted_and_not_stamped(self, tmp_path: Path) -> None:
        """ "Counters increment ONLY on confirmed send" (global constraints):
        the PR still stages, but `pages` stays 0 and `paged_at` stays None so
        the 24h clock has not started."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()

        stats = _tick(
            root, store_dir, recorder=recorder, transport=_FakeTransport(recorder, ok=False)
        )

        assert (stats.prs, stats.pages) == (1, 0)
        assert ShepherdStore(store_dir).jobs()[0].paged_at is None


class TestWriterFirst:
    """F7 #12 discriminator: the poll is step 1, eligibility is step 2."""

    def _setup(self, tmp_path: Path) -> tuple[Path, Path, _Recorder, _FakeRunner, _FakeListPrs]:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        store = ShepherdStore(store_dir)
        # Identity A: an OPEN job for (RSI-A7, TERMINAL) whose PR just merged.
        store.append_job(_job())
        # Identity B: a NEW eligible verdict of the SAME (campaign, outcome).
        # Its own PR is only reachable if A's job closed FIRST.
        b = _v(kind="outcome", content_sha256="b" * 64)
        _seed_verdict(store_dir, b)

        memo_path = "docs/adjudications/RSI-A7/abc12345.md"
        memo = _merged_memo(_filled_block(identity=_IDENTITY))
        recorder = _Recorder()
        runner = _FakeRunner(recorder)
        list_prs = _FakeListPrs(recorder, merged=[_merged_pr(path=memo_path)])
        read_memo = _FakeReadMergedMemo({(memo_path, "deadbeefcafe1234"): memo})
        self._read_memo = read_memo
        return root, store_dir, recorder, runner, list_prs

    def test_a_merge_closes_its_job_before_eligibility_is_computed(self, tmp_path: Path) -> None:
        root, store_dir, recorder, runner, list_prs = self._setup(tmp_path)

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            runner=runner,
            list_prs=list_prs,
            read_merged_memo=self._read_memo,
        )

        # THE discriminator: with the poll first, A's job is closed by the
        # time `open_job_for()` runs, so B opens its OWN PR. Move the poll
        # after the action phase and B is folded onto A's still-open job
        # instead: prs=0, refreshed=1, and `gh pr comment` in place of `gh pr
        # create`. (A statement-level swap of JUST the poll and the
        # `eligible()` call is inert here and deliberately so: the action
        # loop re-reads `open_job_for` live off the ledger rather than
        # trusting an eligibility-time snapshot, which is strictly stronger.
        # The load-bearing edge is poll-before-ACTION — see the task-10a
        # report's mutation table.)
        assert (stats.polled_rows, stats.prs, stats.refreshed) == (1, 1, 0)
        assert stats.parse_errors == 0, "the merged block really parsed — a real adopt row"
        assert len(runner.argvs_starting("gh", "pr", "create")) == 1
        assert runner.argvs_starting("gh", "pr", "comment") == []

    def test_the_adjudication_row_is_written_before_gh_pr_create(self, tmp_path: Path) -> None:
        root, store_dir, recorder, runner, list_prs = self._setup(tmp_path)
        original = ShepherdStore.append_adjudication

        def _spy(self: ShepherdStore, row: Adjudication) -> None:
            recorder.note("adjudication append")
            original(self, row)

        ShepherdStore.append_adjudication = _spy  # type: ignore[method-assign]
        try:
            _tick(
                root,
                store_dir,
                recorder=recorder,
                runner=runner,
                list_prs=list_prs,
                read_merged_memo=self._read_memo,
            )
        finally:
            ShepherdStore.append_adjudication = original  # type: ignore[method-assign]

        assert recorder.index("adjudication append") < recorder.index("gh pr create")


class TestNullAndNegativeControls:
    def test_an_acked_a7_verdict_still_fires(self, tmp_path: Path) -> None:
        """N1: eligibility NEVER consults `acks.log` (spec §3.1). This verdict
        is pre-acked — `VerdictStore.pending()` would return nothing — and the
        shepherd must fire anyway. Also asserts the shepherd never wrote to
        either collector-owned file."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        v = _v()
        _seed_verdict(store_dir, v)
        _seed_ack(store_dir, v)
        assert VerdictStore(store_dir / "verdicts.log", store_dir / "acks.log").pending() == []
        before = {p: (store_dir / p).read_bytes() for p in ("verdicts.log", "acks.log")}
        recorder = _Recorder()

        stats = _tick(root, store_dir, recorder=recorder)

        assert stats.prs == 1, "an acked-but-unadjudicated verdict is exactly A7's live state"
        for name, blob in before.items():
            assert (store_dir / name).read_bytes() == blob, f"the shepherd wrote {name}"

    def test_a_routine_outcome_never_stages_anything(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v(outcome="SATISFIABLE", actionable=False))
        recorder = _Recorder()

        stats = _tick(root, store_dir, recorder=recorder)

        assert (stats.eligible, stats.prs, stats.pages) == (0, 0, 0)
        assert stats.max_stage_latency_s is None

    def test_an_already_adjudicated_identity_never_stages_again(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        ShepherdStore(store_dir).append_adjudication(
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=_VERDICT_AT,
                decision="adopt",
                chosen_option="option-1",
                pr_url=_PR_URL,
                merge_commit_sha="deadbeef",
                operator_note="already decided",
            )
        )
        recorder = _Recorder()

        stats = _tick(root, store_dir, recorder=recorder)

        assert (stats.eligible, stats.prs) == (0, 0)

    def test_the_allowlist_fences_the_pilot(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()

        stats = _tick(root, store_dir, recorder=recorder, allowlist={PILOT_IDENTITIES["a8"]})

        assert (stats.eligible, stats.prs) == (0, 0)


class TestCoalescing:
    def test_an_open_job_for_the_pair_refreshes_and_never_pages(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        ShepherdStore(store_dir).append_job(_job(paged_at=_VERDICT_AT))
        _seed_verdict(store_dir, _v(kind="outcome", content_sha256="b" * 64))
        recorder = _Recorder()
        runner = _FakeRunner(recorder)
        transport = _FakeTransport(recorder)

        stats = _tick(root, store_dir, recorder=recorder, runner=runner, transport=transport)

        assert (stats.prs, stats.refreshed, stats.pages, stats.repages) == (0, 1, 0, 0)
        assert len(runner.argvs_starting("gh", "pr", "comment")) == 1
        assert runner.argvs_starting("gh", "pr", "create") == []
        assert transport.sent == [], "a coalesced verdict is not a new adjudication event"


class TestOneDraftPerTick:
    def test_two_eligible_identities_draft_across_two_ticks(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        # Different `outcome` => different coalescing key, so BOTH want their
        # own PR; only the first may have one this tick.
        _seed_verdict(store_dir, _v(), at=_VERDICT_AT)
        _seed_verdict(
            store_dir,
            _v(kind="outcome", outcome="HALT", content_sha256="b" * 64),
            at=_VERDICT_AT + 10.0,
        )
        recorder = _Recorder()

        first = _tick(root, store_dir, recorder=recorder)
        assert (first.eligible, first.prs) == (2, 1)

        second = _tick(root, store_dir, recorder=recorder, now=_NOW + 900.0)
        assert (second.eligible, second.prs) == (1, 1)

        outcomes = sorted(j.outcome for j in ShepherdStore(store_dir).jobs())
        assert outcomes == ["HALT", "TERMINAL"]

    def test_the_oldest_eligible_verdict_drafts_first(self, tmp_path: Path) -> None:
        """Deterministic order: oldest ledger `_at` stamp first, so the
        longest-waiting question is never starved by a newer arrival."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(
            store_dir,
            _v(kind="outcome", outcome="HALT", content_sha256="b" * 64),
            at=_VERDICT_AT + 10.0,
        )
        _seed_verdict(store_dir, _v(), at=_VERDICT_AT)
        recorder = _Recorder()

        _tick(root, store_dir, recorder=recorder)

        assert [j.outcome for j in ShepherdStore(store_dir).jobs()] == ["TERMINAL"]


class TestRestartDrill:
    def test_a_second_identical_tick_stages_nothing_further(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()

        first = _tick(root, store_dir, recorder=recorder)
        runner = _FakeRunner(recorder)
        transport = _FakeTransport(recorder)
        second = _tick(root, store_dir, recorder=recorder, runner=runner, transport=transport)

        assert first.prs == 1
        assert second == TickStats(0, 0, 0, 0, 0, 0, 0, 0, None)
        assert runner.calls == []
        assert transport.sent == []

    def test_a_kill_between_create_and_job_append_adopts_the_pr(self, tmp_path: Path) -> None:
        """Crash recovery: the branch/PR exists on the remote but no job row
        was ever written. The next tick must ADOPT it — never a second PR."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        runner = _FakeRunner(recorder, existing_pr=_PR_URL)

        stats = _tick(root, store_dir, recorder=recorder, runner=runner)

        assert stats.prs == 1
        assert runner.argvs_starting("gh", "pr", "create") == [], "no second PR, ever"
        assert ShepherdStore(store_dir).jobs()[0].pr_url == _PR_URL


class TestPerIdentityContainment:
    def test_an_over_budget_pack_leaves_the_identity_eligible_and_pages_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        (root / _ARTIFACT).write_text("x" * (PACK_BYTE_BUDGET + 1))
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        runner = _FakeRunner(recorder)
        transport = _FakeTransport(recorder)

        stats = _tick(root, store_dir, recorder=recorder, runner=runner, transport=transport)

        assert (stats.errors, stats.prs, stats.eligible) == (1, 0, 1)
        assert runner.argvs_starting("gh", "pr", "create") == []
        assert ShepherdStore(store_dir).jobs() == [], "no job row for a failed draft"
        assert len(transport.sent) == 1, "exactly one failure page"
        assert "draft failed" in transport.sent[0][0]

        # Still eligible next tick — the failure is not terminal for the identity.
        again = _tick(root, store_dir, recorder=_Recorder(), now=_NOW + 900.0)
        assert again.eligible == 1

    def test_a_claude_AUTH_failure_is_loud_errors_and_a_named_page(self, tmp_path: Path) -> None:
        """2026-10-19: the shepherd's claude_cli client 401'd on gmk (latent:
        no verdict had been eligible). The tick's existing containment is the
        fail-loud — ERROR log, `errors` → exit 1 → OnFailure alarm, and one
        page — and the typed transport error NAMES the cause in that page."""
        from sibyl.claude_cli import ClaudeCliAuthError

        class _AuthFailingInvoke(_FakeInvoke):
            def __call__(self, prompt: str) -> _CliResponse:
                self.recorder.note("claude draft")
                raise ClaudeCliAuthError(
                    'claude CLI exited 1: {"api_error_status":401,'
                    '"result":"Failed to authenticate"}'
                )

        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        transport = _FakeTransport(recorder)

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            transport=transport,
            invoke=_AuthFailingInvoke(recorder),
        )

        assert (stats.errors, stats.prs, stats.eligible) == (1, 0, 1)
        [(headline, body)] = transport.sent
        assert "draft failed" in headline
        assert "ClaudeCliAuthError" in body
        assert "401" in body

    def test_a_lint_failure_is_contained_the_same_way(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        runner = _FakeRunner(recorder)

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            runner=runner,
            invoke=_FakeInvoke(recorder, broken=True),
        )

        assert (stats.errors, stats.prs) == (1, 0)
        assert runner.argvs_starting("gh", "pr", "create") == []

    def test_a_poll_failure_does_not_stop_the_draft_phase(self, tmp_path: Path) -> None:
        """...and vice versa: the two phases are independently contained."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()

        class _Boom:
            def __call__(self, state: str) -> list[dict[str, Any]]:
                raise RuntimeError("gh exploded")

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            list_prs=_Boom(),  # type: ignore[arg-type]
        )

        assert (stats.errors, stats.prs, stats.polled_rows) == (1, 1, 0)


class TestStoreFailureContainment:
    """Ruling 19: the three store calls that used to sit outside the
    per-phase try/except. A ledger read/write failure must be SURFACED
    (`errors`, hence exit 1) and must never propagate out of `tick` — a
    crash there would skip the phases that had not run yet."""

    def test_an_unreadable_jobs_ledger_skips_the_identity_instead_of_crashing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        runner = _FakeRunner(recorder)

        def _boom(self: ShepherdStore, campaign: str, outcome: str) -> ShepherdJob | None:
            raise RuntimeError("jobs ledger unreadable")

        monkeypatch.setattr(ShepherdStore, "open_job_for", _boom)
        stats = _tick(root, store_dir, recorder=recorder, runner=runner)

        assert (stats.errors, stats.prs, stats.refreshed) == (1, 0, 0)
        assert runner.argvs_starting("gh", "pr", "create") == [], (
            "fail CLOSED: without a trustworthy coalescing answer, drafting "
            "could open a duplicate PR for a question that already has one"
        )

    def test_a_failed_job_append_leaves_the_pr_for_next_tick_adoption(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        runner = _FakeRunner(recorder)
        transport = _FakeTransport(recorder)

        def _boom(self: ShepherdStore, job: ShepherdJob) -> None:
            raise RuntimeError("jobs ledger not writable")

        monkeypatch.setattr(ShepherdStore, "append_job", _boom)
        stats = _tick(root, store_dir, recorder=recorder, runner=runner, transport=transport)

        assert (stats.errors, stats.prs, stats.pages) == (1, 1, 0)
        assert len(runner.argvs_starting("gh", "pr", "create")) == 1
        assert transport.sent == [], "no page: append_page would have nothing to stamp"
        # The orphan is recovered automatically — the identity is still
        # eligible (no open job) and the next tick's deterministic branch
        # lookup ADOPTS this PR rather than opening a second one, exactly as
        # `TestRestartDrill::…adopts_the_pr` proves.

    def test_a_failing_jobs_read_never_propagates_out_of_tick(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both `eligible()` and the repage sweep read `store.jobs()`; with
        the ledger unreadable BOTH are contained, so the tick returns
        `errors=2` rather than raising. Remove either try/except and this
        raises instead."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        recorder = _Recorder()

        def _boom(self: ShepherdStore) -> list[ShepherdJob]:
            raise RuntimeError("jobs ledger corrupt")

        monkeypatch.setattr(ShepherdStore, "jobs", _boom)
        stats = _tick(root, store_dir, recorder=recorder)

        assert stats.errors == 2
        assert stats.detected is False


class TestParseErrorDetection:
    def test_a_parse_error_row_is_a_detection_even_with_the_page_cap_spent(
        self, tmp_path: Path
    ) -> None:
        """Ruling 14 CARRY (task-9 review Important #2). The cap is already
        spent, so `_page_parse_error` silently sends nothing — the row is the
        only trace, and it MUST still read as a detection."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        store = ShepherdStore(store_dir)
        store.append_job(_job(paged_at=_VERDICT_AT, repaged_at=_VERDICT_AT + 1.0))
        memo_path = "docs/adjudications/RSI-A7/abc12345.md"
        recorder = _Recorder()
        transport = _FakeTransport(recorder)
        list_prs = _FakeListPrs(recorder, merged=[_merged_pr(path=memo_path)])
        read_memo = _FakeReadMergedMemo(
            {(memo_path, "deadbeefcafe1234"): "prose with no decision block at all\n"}
        )

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            transport=transport,
            list_prs=list_prs,
            read_merged_memo=read_memo,
        )

        assert stats.parse_errors == 1
        assert stats.pages == 0, "the durable cap was already spent"
        assert transport.sent == []
        assert stats.detected is True, "a parse-error row is a detection on its own"
        assert stats.errors == 0, "a parse error is a detection, not a breakage"

    def test_a_conflict_page_with_no_row_is_still_a_detection(self, tmp_path: Path) -> None:
        """Ruling 18 (task-10a review CRITICAL), the reviewer's reproduction.

        A SECOND PR merges an answer for an identity that already carries a
        terminal decision. Ruling 14 writes NO adjudication row (first-wins)
        but DOES send a "conflicting adjudication ignored" page. Before the
        fix that page was invisible: the tick reported
        `TickStats(0, 0, 0, 0, 0, 0, 0, 0, None)` / `detected=False` while a
        real Telegram message had gone out — a confirmed page that mapped to
        exit 0.
        """
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        store = ShepherdStore(store_dir)
        store.append_adjudication(
            Adjudication(
                identity=_IDENTITY,
                campaign="RSI-A7",
                decided_at=_VERDICT_AT,
                decision="adopt",
                chosen_option="option-1",
                pr_url=_PR_URL,
                merge_commit_sha="sha-one",
                operator_note="the FIRST decision, which stands",
            )
        )
        pr_b_url = "https://github.com/sibyl-o/sibyl/pull/9002"
        memo_path_b = "docs/adjudications/RSI-A7/def67890.md"
        sha_b = "cafebabefeed0000"
        store.append_job(_job(pr_url=pr_b_url, paged_at=None))
        recorder = _Recorder()
        transport = _FakeTransport(recorder)

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            transport=transport,
            list_prs=_FakeListPrs(
                recorder, merged=[_merged_pr(url=pr_b_url, path=memo_path_b, sha=sha_b)]
            ),
            read_merged_memo=_FakeReadMergedMemo(
                {
                    (memo_path_b, sha_b): _merged_memo(
                        _filled_block(identity=_IDENTITY, decision="reject")
                    )
                }
            ),
        )

        assert len(transport.sent) == 1
        assert "conflicting" in transport.sent[0][0].lower()
        # Panel F8, CN-3: first-wins still means no second TERMINAL row, but
        # the skip now writes a durable non-terminal `conflict_ignored` row so
        # the event outlives a Telegram outage. `polled_rows` counts rows
        # APPENDED, so it follows.
        assert stats.polled_rows == 1
        assert [a.decision for a in ShepherdStore(store_dir).adjudications()] == [
            "adopt",
            "conflict_ignored",
        ], "first-wins: the terminal decision on record is still the FIRST one"
        assert stats.pages == 1, "the confirmed conflict page must reach TickStats"
        assert stats.detected is True
        assert stats.errors == 0, "a conflict is a detection, not a breakage"

    def test_a_clean_tick_is_not_a_detection(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        recorder = _Recorder()

        assert _tick(root, store_dir, recorder=recorder).detected is False


class TestPollContainmentReachesTheExitContract:
    """Panel F8, CN-2, at the tick level. Per-PR containment is only half the
    fix — a contained failure that never reaches `TickStats.errors` would exit
    42 (blessed) or 0 instead of 1, so `OnFailure` would never fire."""

    def test_a_poll_error_is_folded_into_tickstats_errors(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        ShepherdStore(store_dir).append_job(_job(status="open"))
        recorder = _Recorder()
        # Two memo files in one PR -> `_only_memo_path` refuses.
        bad = _merged_pr(path="docs/adjudications/RSI-A7/abc12345.md")
        bad["files"].append({"path": "docs/adjudications/RSI-A7/second.md", "additions": 1})

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            list_prs=_FakeListPrs(recorder, merged=[bad]),
        )

        assert stats.errors == 1
        assert stats.polled_rows == 0

    def test_a_skipped_foreign_pr_is_not_an_error(self, tmp_path: Path) -> None:
        """The operator's own follow-up fix-PR — which `_page_parse_error`'s
        body explicitly asks them to open — has no shepherd job. Counting that
        as an error would exit 1 on every tick for as long as the PR stayed in
        the `--limit 100` window: punishing the operator for following the
        printed remedy."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        recorder = _Recorder()
        memo_path = "docs/adjudications/RSI-A7/abc12345.md"

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            list_prs=_FakeListPrs(recorder, merged=[_merged_pr(path=memo_path)]),
            read_merged_memo=_FakeReadMergedMemo(
                {(memo_path, "deadbeefcafe1234"): "no decision block here at all\n"}
            ),
        )

        assert stats.errors == 0
        assert stats.polled_rows == 0
        assert stats.detected is False

    def test_a_foreign_multi_file_bundle_does_not_exit_1_through_the_tick(
        self, tmp_path: Path
    ) -> None:
        """gmk 2026-09-02 → 09-07: PR #2094 (a README plus four JSON artifacts
        under docs/adjudications/vs10/, no shepherd job) made every tick exit
        1 — 472 OnFailure pages. The poll-level tests pin `skipped`, this pins
        the fold that actually paged: `PollOutcome` → `TickStats.errors` →
        exit. Foreign bundle ⇒ errors 0, nothing detected."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        recorder = _Recorder()
        bundle = _merged_pr(path="docs/adjudications/vs10/README.md")
        bundle["files"].extend(
            {"path": f"docs/adjudications/vs10/{name}", "additions": 1}
            for name in ("aa_report.json", "manifest.json", "verdict.json")
        )

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            list_prs=_FakeListPrs(recorder, merged=[bundle]),
            read_merged_memo=_FakeReadMergedMemo({}),
        )

        assert stats.errors == 0
        assert stats.polled_rows == 0
        assert stats.detected is False

    def test_a_merged_pr_never_produces_a_withdrawn_row_through_the_tick(
        self, tmp_path: Path
    ) -> None:
        """CN-1 end to end: one merged PR, one tick, both passes."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        store = ShepherdStore(store_dir)
        store.append_job(_job(status="open"))
        recorder = _Recorder()
        memo_path = "docs/adjudications/RSI-A7/abc12345.md"

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            list_prs=_FakeListPrs(recorder, merged=[_merged_pr(path=memo_path)]),
            read_merged_memo=_FakeReadMergedMemo(
                {(memo_path, "deadbeefcafe1234"): "prose with no decision block at all\n"}
            ),
        )

        assert stats.parse_errors == 1
        assert [a.decision for a in store.adjudications()] == ["parse_error"]
        assert [j.status for j in store.jobs()] == ["done"]


class TestUndeliveredDetection:
    """Panel F8, CN-9. A detection whose page was declined by the transport
    leaves `pages=0 errors=0` and exit 42 — which the unit blesses, so every
    surface reads green while the operator was never told."""

    def test_a_staged_pr_whose_page_was_refused_is_flagged(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        transport = _FakeTransport(recorder, ok=False)

        stats = _tick(root, store_dir, recorder=recorder, transport=transport)

        assert (stats.prs, stats.pages, stats.repages) == (1, 0, 0)
        assert stats.detected is True
        assert vs.undelivered_detection(stats) is True

    def test_a_delivered_page_is_not_flagged(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()

        stats = _tick(root, store_dir, recorder=recorder)

        assert (stats.prs, stats.pages) == (1, 1)
        assert vs.undelivered_detection(stats) is False

    def test_a_clean_tick_is_not_flagged(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)

        stats = _tick(root, store_dir, recorder=_Recorder())

        assert stats.detected is False
        assert vs.undelivered_detection(stats) is False


class TestRepage:
    def test_an_unadjudicated_job_repages_after_24h_and_is_stamped(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        ShepherdStore(store_dir).append_job(_job(paged_at=_NOW - 25 * 3600.0))
        recorder = _Recorder()
        transport = _FakeTransport(recorder)

        stats = _tick(root, store_dir, recorder=recorder, transport=transport)

        assert (stats.repages, stats.pages) == (1, 0)
        assert len(transport.sent) == 1
        assert ShepherdStore(store_dir).jobs()[0].repaged_at == _NOW

    def test_a_freshly_paged_job_is_never_repaged_in_the_same_tick(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        transport = _FakeTransport(recorder)

        stats = _tick(root, store_dir, recorder=recorder, transport=transport)

        assert (stats.pages, stats.repages) == (1, 0)
        assert len(transport.sent) == 1


class TestLock:
    def test_a_tick_under_a_held_lock_does_nothing_at_all(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        store_dir.mkdir(parents=True, exist_ok=True)
        lock = store_dir / ".shepherd.lock"
        recorder = _Recorder()
        runner = _FakeRunner(recorder)
        transport = _FakeTransport(recorder)
        list_prs = _FakeListPrs(recorder)
        invoke = _FakeInvoke(recorder)

        fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stats = _tick(
                root,
                store_dir,
                recorder=recorder,
                runner=runner,
                transport=transport,
                list_prs=list_prs,
                invoke=invoke,
            )
        finally:
            os.close(fd)

        assert stats == TickStats(0, 0, 0, 0, 0, 0, 0, 0, None)
        assert recorder.events == [], "zero gh / claude / telegram calls under a held lock"
        assert (runner.calls, transport.sent, list_prs.calls, invoke.prompts) == ([], [], [], [])
        assert not (store_dir / "shepherd_jobs.log").exists()

    def test_a_lock_that_cannot_be_taken_at_all_is_a_breakage_not_an_idle_tick(
        self, tmp_path: Path
    ) -> None:
        """Contention is `EAGAIN` and means "nothing to do"; anything else
        (here `ENOTDIR` — the store path's parent is a FILE) means the
        instrument is broken. Reporting a broken instrument as a clean skip
        is exactly the silence this component exists to remove."""
        root = tmp_path / "repo"
        _seed_repo(root)
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("this is a file, not a directory\n")
        recorder = _Recorder()
        runner = _FakeRunner(recorder)

        stats = tick(root, blocker / "ledger", allowlist=None, run_git=runner, run_gh=runner)

        assert stats == TickStats(0, 0, 0, 0, 0, 0, 0, 1, None)
        assert stats.errors == 1, "surfaced as a breakage -> exit 1"
        assert stats.detected is False
        assert runner.calls == []

    def test_the_lock_is_released_when_the_tick_body_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A crashed tick must not wedge the timer forever."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        recorder = _Recorder()
        runner = _FakeRunner(recorder)

        def _boom(*args: object, **kwargs: object) -> TickStats:
            raise RuntimeError("boom, mid-tick")

        monkeypatch.setattr(vs, "_tick_locked", _boom)
        # Keeping the traceback alive deliberately keeps `tick`'s frame — and
        # therefore its `held` context manager — reachable, so CPython's
        # refcounting cannot quietly release the flock via generator GC. Only
        # the explicit `finally` can, which is what this test is for.
        traceback = None
        try:
            tick(root, store_dir, allowlist=None, run_git=runner, run_gh=runner)
        except RuntimeError as exc:
            traceback = exc.__traceback__
        assert traceback is not None, "the tick body's failure must still propagate"

        fd = os.open(store_dir / ".shepherd.lock", os.O_WRONLY | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        assert traceback is not None

    def test_the_lock_is_released_after_a_normal_tick(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()

        _tick(root, store_dir, recorder=recorder)

        fd = os.open(store_dir / ".shepherd.lock", os.O_WRONLY | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)


class TestProductionDefaults:
    def test_the_unset_seams_resolve_to_their_real_backings(self, tmp_path: Path) -> None:
        """A consumer whose producer was never wired is dead on arrival: every
        test above injects `list_prs`/`read_merged_memo`/`transport`, so none
        of them proves the `None` path resolves at all. This one passes ONLY
        `run_git`/`run_gh` (the two seams with no in-module default, by
        design) and checks the real `gh pr list` argv actually reached the
        runner — i.e. `make_real_list_prs` was wired, not merely present."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        runner = _FakeRunner(_Recorder())

        stats = tick(root, store_dir, allowlist=None, run_git=runner, run_gh=runner)

        assert stats.errors == 0, "a store directory with no verdicts.log yet is not an error"
        assert stats.detected is False
        states = [c[c.index("--state") + 1] for c in runner.argvs_starting("gh", "pr", "list")]
        assert states == ["merged", "closed"]


class TestCollectorIndependence:
    def test_the_collector_never_references_the_shepherd(self) -> None:
        """The fail-open layer (spec §3.4): mask the shepherd unit and the
        collector still pages. A one-way import graph is what makes that
        structurally true rather than merely intended — the shepherd may
        read the collector's ledger, never the reverse."""
        collector = importlib.import_module("sibyl.monitoring.verdict_collector")
        src = Path(collector.__file__ or "").read_text()
        assert "shepherd" not in src.lower()
        assert not [
            name
            for name in vars(collector)
            if isinstance(vars(collector)[name], ModuleType)
            and "shepherd" in getattr(vars(collector)[name], "__name__", "")
        ]


class TestModuleIsolation:
    def test_the_module_never_shells_out_outside_its_injected_seams(self) -> None:
        """No `systemctl`, and no `subprocess.<x>` other than the RETURN-TYPE
        `CompletedProcess` the `RunProc` seam is shaped on. The binaries are
        reached solely through the injected `run_git`/`run_gh` callables, so
        a production default of `run_git=subprocess.run` — which is not a
        call and would therefore slip past a call-only scan — reddens this.
        """
        src = Path(vs.__file__).read_text()
        assert "systemctl" not in src
        live = [
            f"line {node.lineno}: subprocess.{node.attr}"
            for node in ast.walk(ast.parse(src))
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "subprocess"
            and node.attr != "CompletedProcess"
        ]
        assert live == [], f"live subprocess use in verdict_shepherd: {live}"


class TestPendingSummary:
    def test_none_when_nothing_is_pending(self, tmp_path: Path) -> None:
        assert pending_summary(store_dir=tmp_path) is None

    def test_open_jobs_and_undrafted_verdicts_are_both_counted(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "ledger"
        store = ShepherdStore(store_dir)
        store.append_job(_job(pr_url=_PR_URL))
        a8 = _v(
            source="data/research/rsi_run4_a8/outcome.json",
            run="rsi_run4_a8",
            kind="outcome",
            outcome="VOID",
            content_sha256="c" * 64,
        )
        _seed_verdict(store_dir, a8)

        assert pending_summary(store_dir=store_dir) == (
            f"2 unadjudicated verdict(s): RSI-A7 TERMINAL (PR {_PR_URL}), RSI-A8 VOID (no PR yet)"
        )

    def test_entries_are_ordered_by_campaign_not_by_insertion(self, tmp_path: Path) -> None:
        """The two populations are gathered open-jobs-first, so insertion
        order alone would print RSI-A8 before RSI-A7 here."""
        store_dir = tmp_path / "ledger"
        a8_identity = ("rsi_run4_a8", "-", "outcome", "c" * 64)
        ShepherdStore(store_dir).append_job(
            _job(identity=a8_identity, campaign="RSI-A8", outcome="VOID", pr_url=_PR_URL)
        )
        _seed_verdict(store_dir, _v())

        assert pending_summary(store_dir=store_dir) == (
            f"2 unadjudicated verdict(s): RSI-A7 TERMINAL (no PR yet), RSI-A8 VOID (PR {_PR_URL})"
        )

    def test_a_closed_job_is_not_pending(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "ledger"
        ShepherdStore(store_dir).append_job(_job(status="done"))
        assert pending_summary(store_dir=store_dir) is None


class TestFreeTextOnThePageSurfaceIsCollapsed:
    """Panel F8 re-review: CN-6's Telegram half (`_one_line`) shipped with ZERO
    test coverage — the pack half was pinned, the page half was not.

    Page bodies are line-oriented records an operator reads under alarm, and
    every free-text value on that surface comes from somewhere the shepherd
    does not control: `Verdict.headline` is built by `verdict_ledger`'s
    adapters out of artifact-JSON strings, a `ParseError.reason` quotes the
    operator's own memo, and a draft-failure reason carries an exception's
    text (which, via `_run_ok`, embeds a subprocess's raw stderr). A newline in
    any of them forges additional lines that read exactly like the real ones.
    """

    def test_one_line_collapses_a_newline_run(self) -> None:
        assert vs._one_line("a\n\nb") == "a b"

    def test_one_line_collapses_crlf_and_tabs(self) -> None:
        assert vs._one_line("a\r\nb\tc") == "a b c"

    def test_one_line_strips_leading_and_trailing_whitespace(self) -> None:
        assert vs._one_line("\n  padded  \n") == "padded"

    def test_one_line_leaves_ordinary_text_untouched(self) -> None:
        assert vs._one_line("derivation TERMINAL — terminal_non_powerable") == (
            "derivation TERMINAL — terminal_non_powerable"
        )

    def test_one_line_collapses_a_forged_key_value_line(self) -> None:
        assert "\nFORGED" not in vs._one_line("boom\nFORGED: injected")

    def test_a_draft_failure_reason_reaches_the_transport_collapsed(self) -> None:
        """The page-body assertion, on the path the re-review named. Direct
        call so the crafted reason is exact — the tick-level twin below proves
        the same text really does arrive here through a real failure."""
        recorder = _Recorder()
        transport = _FakeTransport(recorder)

        sent = vs._page_draft_failure(
            identity=_IDENTITY,
            campaign="RSI-A7",
            outcome="TERMINAL",
            reason="RuntimeError: boom\nFORGED: injected",
            transport=transport,  # type: ignore[arg-type]
        )

        assert sent is True
        _headline, body = transport.sent[0]
        assert "FORGED: injected" in body, "the text is collapsed, never dropped"
        assert "\nFORGED" not in body, "a forged line can never stand on its own"
        assert body.count("Reason: ") == 1
        # The body's own line structure is intact: exactly the three lines the
        # function writes, none of them contributed by the reason.
        assert len(body.splitlines()) == 3

    def test_a_real_draft_failure_carries_stderr_through_collapsed(self, tmp_path: Path) -> None:
        """End to end through `tick`: `_run_ok` embeds a subprocess's raw
        stderr in the RuntimeError it raises, so a multi-line stderr is the
        realistic carrier of this payload — not a hand-written string."""

        class _MultilineStderrRunner(_FakeRunner):
            def __call__(
                self, argv: list[str], **kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                if argv[:3] == ["gh", "pr", "create"]:
                    self.calls.append(list(argv))
                    self.recorder.note(" ".join(argv[:3]))
                    return subprocess.CompletedProcess(
                        argv, 1, "", "push rejected\nFORGED: injected\n"
                    )
                return super().__call__(argv, **kwargs)

        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v())
        recorder = _Recorder()
        transport = _FakeTransport(recorder)

        stats = _tick(
            root,
            store_dir,
            recorder=recorder,
            runner=_MultilineStderrRunner(recorder),
            transport=transport,
        )

        assert (stats.errors, stats.prs) == (1, 0)
        [(headline, body)] = transport.sent
        assert "draft failed" in headline
        assert "FORGED: injected" in body
        assert "\nFORGED" not in body

    def test_a_newline_bearing_headline_reaches_the_page_collapsed(self, tmp_path: Path) -> None:
        """The `page()` path's twin: the headline is the field
        `verdict_ledger`'s adapters build out of artifact-JSON free text, so it
        is the one most likely to carry a `\\n` with no adversary involved."""
        root = tmp_path / "repo"
        store_dir = tmp_path / "ledger"
        _seed_repo(root)
        _seed_verdict(store_dir, _v(headline="drift\nPR: https://evil.example/1"))
        recorder = _Recorder()
        transport = _FakeTransport(recorder)

        _tick(root, store_dir, recorder=recorder, transport=transport)

        [(headline, body)] = transport.sent
        assert "\n" not in headline, "a headline is one line, always"
        assert "https://evil.example/1" in headline
        assert "evil.example" not in body, "the forged PR line never reaches the body"
