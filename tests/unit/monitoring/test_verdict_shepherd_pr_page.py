"""Task 8: verdict_shepherd — draft PR, coalescing refresh, Markdown-off
paging, the durable-cap-respecting repage truth table.

Four functions, one shared file (per the plan's wave-3 sequencing: T7 -> T8
-> T9 -> T10a all edit `verdict_shepherd.py` in place):

* `open_adjudication_pr` — writes the memo FILE (never the PR body),
  branches/commits/pushes/creates a DRAFT PR via an injected `run_git`
  seam, and adopts a pre-existing PR on crash recovery instead of ever
  opening a second one.
* `refresh_pr` — the `(campaign, outcome)` coalescing surface: upserts ONE
  marker PR comment via an injected `run_gh` seam, never a second comment,
  never a page.
* `page` — one informational Telegram send via
  `verdict_transport.TelegramTransport` (`parse_mode=None` always); returns
  the confirmed-send bool and never touches the store itself.
* `maybe_repage` — the 24h truth table; also never touches the store.

`run_git`/`run_gh` are fakes shaped like `subprocess.run`: called as
`fn(argv, cwd=..., capture_output=True, text=True, env=..., timeout=...)`
and returning a `subprocess.CompletedProcess`, matching this repo's existing
`sibyl.optim.pr_writer`/`kill_switch_investigator` fake-runner convention
(see `tests/unit/optim/test_pr_writer.py::_make_runner`). `argv[0]` is
always the real binary name (`"git"` or `"gh"`), and JSON fixtures mirror
real `gh 2.98` output shapes (`gh pr list --json url` -> `[{"url": ...}]`;
`gh pr create` -> the PR URL as the last stdout line — verified against the
`gh` binary actually installed on this box).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from sibyl.chat_ops.telegram_sender import SendResult
from sibyl.monitoring.shepherd_memo import DECISION_FENCE
from sibyl.monitoring.shepherd_store import PILOT_IDENTITIES, ShepherdJob
from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_shepherd import (
    maybe_repage,
    open_adjudication_pr,
    page,
    refresh_pr,
)

_IDENTITY = PILOT_IDENTITIES["a7"]


def _v(**kw: object) -> Verdict:
    base: dict[str, object] = dict(
        source="data/research/rsi_run4_a7/derivation_report.json",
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


def _job(**kw: object) -> ShepherdJob:
    base: dict[str, object] = dict(
        identity=_IDENTITY,
        campaign="RSI-A7",
        outcome="TERMINAL",
        pr_url="https://github.com/sibyl-o/sibyl/pull/9001",
        created_at=1_000_000.0,
        paged_at=None,
        repaged_at=None,
        status="open",
    )
    base.update(kw)
    return ShepherdJob(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# open_adjudication_pr — fake run_git models real git/gh output shapes
# ---------------------------------------------------------------------------


class _FakeRunner:
    """Models real `git`/`gh` subprocess behavior closely enough for
    `open_adjudication_pr` to exercise every step: `gh pr list --json url`
    returns a JSON array of `{"url": ...}` rows (real `gh 2.98` shape);
    `git rev-parse HEAD` returns a fake sha; `gh pr create` prints the PR
    URL as the trailing stdout line, matching `pr_writer.extract_pr_url`'s
    parsing convention. `git add`'s handler reads back whatever the
    production code wrote to `cwd` at that exact moment — the only way to
    observe the file content before the throwaway worktree is torn down in
    `open_adjudication_pr`'s own `finally`.
    """

    def __init__(
        self,
        *,
        existing_pr: str | None = None,
        create_url: str | None = None,
        fail_prefix: tuple[str, ...] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.existing_pr = existing_pr
        self.create_url = create_url or "https://github.com/sibyl-o/sibyl/pull/9101"
        self.written_files: dict[str, str | None] = {}
        #: When set, the FIRST call whose argv starts with this prefix
        #: returns a non-zero `CompletedProcess` instead of its normal
        #: canned success — `_run_ok` raises `RuntimeError` on that, so this
        #: models a real mid-flow subprocess failure (e.g. `gh pr create`
        #: rejected) without needing a separate fake class.
        self.fail_prefix = fail_prefix

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if self.fail_prefix is not None and argv[: len(self.fail_prefix)] == list(self.fail_prefix):
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="simulated failure (fail_prefix matched)"
            )
        if argv[:3] == ["gh", "pr", "list"]:
            rows = [] if self.existing_pr is None else [{"url": self.existing_pr}]
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if argv[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(argv, 0, stdout="deadbeefcafe\n", stderr="")
        if argv[:3] == ["git", "worktree", "add"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:2] == ["git", "add"]:
            cwd = kwargs.get("cwd")
            assert cwd is not None
            for rel in argv[2:]:
                p = Path(str(cwd)) / rel
                self.written_files[rel] = p.read_text() if p.exists() else None
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:2] == ["git", "commit"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:2] == ["git", "push"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(argv, 0, stdout=self.create_url + "\n", stderr="")
        if argv[:3] == ["git", "worktree", "remove"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:3] == ["git", "worktree", "prune"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(f"unmodeled argv in fake runner: {argv}")

    def calls_matching(self, *prefix: str) -> list[list[str]]:
        n = len(prefix)
        return [c for c in self.calls if c[:n] == list(prefix)]


class TestOpenAdjudicationPr:
    def test_happy_path_writes_the_memo_file_and_returns_pr_url(self) -> None:
        fake = _FakeRunner(create_url="https://github.com/sibyl-o/sibyl/pull/9101")
        memo_text = "# Adjudication memo\n\nsome content\n"

        url = open_adjudication_pr(
            memo_text,
            identity=_IDENTITY,
            campaign="RSI-A7",
            outcome="TERMINAL",
            run_git=fake,
        )

        assert url == "https://github.com/sibyl-o/sibyl/pull/9101"
        # written file content == memo_text, pinned byte-for-byte.
        assert fake.written_files == {
            next(iter(fake.written_files)): memo_text,
        }
        written_path = next(iter(fake.written_files))
        assert written_path.startswith("docs/adjudications/RSI-A7/")
        assert written_path.endswith(".md")

    def test_git_add_stages_exactly_one_path_the_memo_path(self) -> None:
        fake = _FakeRunner()
        open_adjudication_pr(
            "memo body", identity=_IDENTITY, campaign="RSI-A7", outcome="TERMINAL", run_git=fake
        )
        add_calls = fake.calls_matching("git", "add")
        assert len(add_calls) == 1
        # argv beyond "git add" is exactly one path — never a directory,
        # never "-A", never a second file.
        assert len(add_calls[0]) == 3
        assert add_calls[0][2].startswith("docs/adjudications/RSI-A7/")

    def test_pr_create_is_draft_never_ready_body_never_carries_the_fence(self) -> None:
        fake = _FakeRunner()
        open_adjudication_pr(
            "memo body\n" + DECISION_FENCE + "\nrun: x\n```",
            identity=_IDENTITY,
            campaign="RSI-A7",
            outcome="TERMINAL",
            run_git=fake,
        )
        create_calls = fake.calls_matching("gh", "pr", "create")
        assert len(create_calls) == 1
        create_argv = create_calls[0]
        assert "--draft" in create_argv
        assert "--ready" not in create_argv
        body = create_argv[create_argv.index("--body") + 1]
        assert DECISION_FENCE not in body
        # --ready must never appear ANYWHERE this function calls run_git.
        assert not any("--ready" in c for c in fake.calls)
        # gh pr merge must never be invoked either (authority boundary).
        assert not fake.calls_matching("gh", "pr", "merge")

    def test_branch_exists_recovery_adopts_and_creates_nothing(self) -> None:
        fake = _FakeRunner(existing_pr="https://github.com/sibyl-o/sibyl/pull/42")
        url = open_adjudication_pr(
            "memo body", identity=_IDENTITY, campaign="RSI-A7", outcome="TERMINAL", run_git=fake
        )
        assert url == "https://github.com/sibyl-o/sibyl/pull/42"
        # Exactly the one adoption-check call — no worktree, no write, no
        # commit, no push, no second gh pr create, no cleanup call either.
        assert fake.calls == fake.calls_matching("gh", "pr", "list")
        assert len(fake.calls) == 1

    def test_branch_name_and_head_flag_agree_across_calls(self) -> None:
        fake = _FakeRunner()
        open_adjudication_pr(
            "memo body", identity=_IDENTITY, campaign="RSI-A7", outcome="TERMINAL", run_git=fake
        )
        list_branch = fake.calls_matching("gh", "pr", "list")[0][
            fake.calls_matching("gh", "pr", "list")[0].index("--head") + 1
        ]
        worktree_branch = fake.calls_matching("git", "worktree", "add")[0][4]
        create_branch = fake.calls_matching("gh", "pr", "create")[0][
            fake.calls_matching("gh", "pr", "create")[0].index("--head") + 1
        ]
        assert list_branch == worktree_branch == create_branch
        assert list_branch.startswith("adjudication/RSI-A7/")

    def test_worktree_is_always_cleaned_up(self) -> None:
        fake = _FakeRunner()
        open_adjudication_pr(
            "memo body", identity=_IDENTITY, campaign="RSI-A7", outcome="TERMINAL", run_git=fake
        )
        add_calls = fake.calls_matching("git", "worktree", "add")
        assert len(add_calls) == 1
        # ["git", "worktree", "add", "-B", branch, tmp, head] — index 5 is
        # the real tempfile.mkdtemp() directory `open_adjudication_pr` wrote
        # the memo into.
        tmp_dir = add_calls[0][5]
        assert fake.calls_matching("git", "worktree", "remove")
        # The real directory is gone — this module's cleanup never depends
        # on the fake's reported success (see `_remove_worktree`'s
        # docstring): a fake that always answers 0 would otherwise leak a
        # real tmpdir on every test run.
        assert not Path(tmp_dir).exists()

    def test_failure_mid_flow_still_removes_the_worktree(self) -> None:
        """Ruling 13 item 1: the happy-path cleanup test above doesn't
        prove `finally` actually runs on a raised failure. Inject a
        mid-flow subprocess failure (`gh pr create` returns non-zero, so
        `_run_ok` raises `RuntimeError`) and confirm the throwaway worktree
        directory is STILL removed once the exception propagates out of
        `open_adjudication_pr`.
        """
        fake = _FakeRunner(fail_prefix=("gh", "pr", "create"))

        with pytest.raises(RuntimeError):
            open_adjudication_pr(
                "memo body",
                identity=_IDENTITY,
                campaign="RSI-A7",
                outcome="TERMINAL",
                run_git=fake,
            )

        add_calls = fake.calls_matching("git", "worktree", "add")
        assert len(add_calls) == 1
        tmp_dir = add_calls[0][5]
        # The failing call actually happened (proves the injected failure
        # was reached, not skipped).
        assert fake.calls_matching("gh", "pr", "create")
        # Cleanup still ran despite the raise, and the real directory is
        # gone — not just the fake's `git worktree remove` call recorded.
        assert fake.calls_matching("git", "worktree", "remove")
        assert not Path(tmp_dir).exists()


# ---------------------------------------------------------------------------
# refresh_pr — upsert-one-comment coalescing
# ---------------------------------------------------------------------------


class _FakeGhComments:
    """Models a PR's comment THREAD, not just this module's own upserts
    (panel F8, CN-7).

    The old double modelled `gh pr comment --edit-last --create-if-none` as
    "creates once, then edits that same comment" — which is what the flags do
    only when the module is the sole author. `gh pr comment --help` is
    explicit that `--edit-last` edits *"the last comment of the CURRENT
    USER"*, i.e. the ACCOUNT, and on gmk that token is the operator's own
    GitHub identity. So this double holds a real thread that OTHER authors can
    post into, serves it through `gh pr view --json comments`, and PATCHes by
    comment id — the shape `refresh_pr` now targets.
    """

    _ID = 1000

    def __init__(self, *, comments: list[dict[str, object]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.comments: list[dict[str, object]] = list(comments or [])
        self.create_count = 0
        self.edit_count = 0

    def add_comment(self, *, body: str, author: str) -> dict[str, object]:
        _FakeGhComments._ID += 1
        cid = _FakeGhComments._ID
        row: dict[str, object] = {
            "id": f"IC_kwDO{cid}",
            "author": {"login": author},
            "body": body,
            "url": f"https://github.com/sibyl-o/sibyl/pull/9001#issuecomment-{cid}",
        }
        self.comments.append(row)
        return row

    @property
    def own_comment_body(self) -> str | None:
        for row in reversed(self.comments):
            if str(row["body"]).startswith("<!-- shepherd-coalesce -->"):
                return str(row["body"])
        return None

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "view"]:
            assert argv[-2:] == ["--json", "comments"]
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"comments": self.comments}), stderr=""
            )
        if argv[:3] == ["gh", "pr", "comment"]:
            assert "--edit-last" not in argv, "edit-last edits by AUTHOR, never by marker"
            body = argv[argv.index("--body") + 1]
            self.add_comment(body=body, author="shepherd")
            self.create_count += 1
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:4] == ["gh", "api", "--method", "PATCH"]:
            target = argv[4]
            body = argv[argv.index("-f") + 1].removeprefix("body=")
            cid = target.rsplit("/", 1)[-1]
            for row in self.comments:
                if str(row["url"]).endswith(f"#issuecomment-{cid}"):
                    row["body"] = body
                    self.edit_count += 1
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            raise AssertionError(f"PATCH targeted comment {cid!r}, which does not exist")
        raise AssertionError(f"unexpected argv {argv}")


class TestRefreshPr:
    def test_two_calls_exactly_one_create_one_edit(self) -> None:
        fake = _FakeGhComments()
        job = _job()
        v1 = _v(content_sha256="a" * 64)
        v2 = _v(content_sha256="b" * 64)

        refresh_pr(job, v1, run_gh=fake)
        refresh_pr(job, v2, run_gh=fake)

        assert fake.create_count == 1
        assert fake.edit_count == 1
        # Every call names THIS PR: the two lookups plus the create and the
        # PATCH (which addresses the comment by id, under this repo's slug).
        assert [c[:3] for c in fake.calls] == [
            ["gh", "pr", "view"],
            ["gh", "pr", "comment"],
            ["gh", "pr", "view"],
            ["gh", "api", "--method"],
        ]
        assert fake.calls[0][3] == job.pr_url
        assert fake.calls[1][3] == job.pr_url
        assert fake.calls[3][4].startswith("repos/sibyl-o/sibyl/issues/comments/")

    def test_body_carries_the_marker_and_new_identity_never_a_page(self) -> None:
        fake = _FakeGhComments()
        job = _job()
        v = _v(content_sha256="c" * 64)
        refresh_pr(job, v, run_gh=fake)
        body = fake.own_comment_body
        assert body is not None
        assert body.startswith("<!-- shepherd-coalesce -->")
        assert "c" * 64 in body
        assert job.campaign in body
        assert job.outcome in body

    def test_an_operator_comment_posted_last_is_never_overwritten(self) -> None:
        """CN-7 (Important). `--edit-last` edits the last comment of the
        CURRENT USER, and the shepherd authenticates as the operator on gmk —
        so an operator note posted AFTER the marker comment was the one the
        next coalesced verdict rewrote. Silent destruction of operator input,
        with no error anywhere."""
        fake = _FakeGhComments()
        job = _job()
        refresh_pr(job, _v(content_sha256="a" * 64), run_gh=fake)
        operator = fake.add_comment(body="holding this until Friday", author="raold")

        refresh_pr(job, _v(content_sha256="b" * 64), run_gh=fake)

        assert operator["body"] == "holding this until Friday"
        assert (fake.create_count, fake.edit_count) == (1, 1)
        assert "b" * 64 in (fake.own_comment_body or "")

    def test_the_marker_comment_is_found_even_when_it_is_not_last(self) -> None:
        fake = _FakeGhComments()
        job = _job()
        refresh_pr(job, _v(content_sha256="a" * 64), run_gh=fake)
        fake.add_comment(body="unrelated review note", author="raold")
        fake.add_comment(body="another one", author="someone-else")

        refresh_pr(job, _v(content_sha256="b" * 64), run_gh=fake)

        markers = [c for c in fake.comments if str(c["body"]).startswith("<!-- shepherd-")]
        assert len(markers) == 1, "never a second marker comment"
        assert "b" * 64 in str(markers[0]["body"])

    def test_an_unreadable_comment_list_creates_rather_than_overwrites(self) -> None:
        """Fail toward a duplicate NOTICE, never toward editing a comment we
        could not positively identify as ours."""

        class _Garbage(_FakeGhComments):
            def __call__(
                self, argv: list[str], **kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                if argv[:3] == ["gh", "pr", "view"]:
                    self.calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, stdout="not json", stderr="")
                return super().__call__(argv, **kwargs)

        fake = _Garbage()
        refresh_pr(_job(), _v(content_sha256="a" * 64), run_gh=fake)
        assert (fake.create_count, fake.edit_count) == (1, 0)


# ---------------------------------------------------------------------------
# page — Markdown-off, confirmed-bool, no store access
# ---------------------------------------------------------------------------


class _FakeTransport:
    def __init__(self, *, confirmed: bool) -> None:
        self.confirmed = confirmed
        self.calls: list[tuple[str, str]] = []

    def send(self, headline: str, body: str) -> bool:
        self.calls.append((headline, body))
        return self.confirmed


class TestPage:
    def test_confirmed_send_returns_true_headline_carries_verdict_headline(self) -> None:
        fake = _FakeTransport(confirmed=True)
        job = _job()
        v = _v(headline="derivation TERMINAL — terminal_non_powerable")
        result = page(job, v, transport=fake)
        assert result is True
        assert len(fake.calls) == 1
        headline, body = fake.calls[0]
        assert "terminal_non_powerable" in headline
        assert job.pr_url in body

    def test_failed_send_returns_false(self) -> None:
        fake = _FakeTransport(confirmed=False)
        result = page(_job(), _v(), transport=fake)
        assert result is False

    def test_page_signature_has_no_store_parameter(self) -> None:
        """Structural pin for "caller stamps via store.append_page ONLY on
        True": `page` itself must have no way to touch the store."""
        import inspect

        params = inspect.signature(page).parameters
        assert "store" not in params

    def test_default_transport_is_real_telegram_transport_parse_mode_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No-injection isolation test: `transport=None` (the production
        default) must construct a real `TelegramTransport`, which always
        calls the underlying primitive with `parse_mode=None` — even for an
        underscore-bearing headline (`terminal_non_powerable`) that
        Markdown-mode would reject. Only `send_telegram_text` is faked; the
        transport's own `send()` runs for real.
        """
        captured: dict[str, object] = {}

        def fake_send_telegram_text(text: str, *, parse_mode: str | None = "compact") -> object:
            captured["text"] = text
            captured["parse_mode"] = parse_mode
            return SendResult(ok=True, message_id=1)

        monkeypatch.setattr(
            "sibyl.monitoring.verdict_transport.send_telegram_text",
            fake_send_telegram_text,
        )
        job = _job()
        v = _v(headline="derivation TERMINAL — terminal_non_powerable")
        result = page(job, v)  # transport=None default
        assert result is True
        assert captured["parse_mode"] is None
        assert "terminal_non_powerable" in str(captured["text"])

    def test_default_transport_returns_false_on_send_result_ok_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_send_telegram_text(text: str, *, parse_mode: str | None = "compact") -> object:
            return SendResult(ok=False, error="telegram 429")

        monkeypatch.setattr(
            "sibyl.monitoring.verdict_transport.send_telegram_text",
            fake_send_telegram_text,
        )
        result = page(_job(), _v(headline="derivation TERMINAL — terminal_non_powerable"))
        assert result is False


# ---------------------------------------------------------------------------
# maybe_repage — the 24h truth table
# ---------------------------------------------------------------------------

_HOUR = 3600.0
_NOW = 2_000_000.0


class TestMaybeRepage:
    def test_paged_24h01m_not_repaged_repages(self) -> None:
        fake = _FakeTransport(confirmed=True)
        job = _job(paged_at=_NOW - (24 * _HOUR + 60), repaged_at=None)
        result = maybe_repage(job, now=_NOW, transport=fake)
        assert result is True
        assert len(fake.calls) == 1

    def test_paged_23h59m_nothing(self) -> None:
        fake = _FakeTransport(confirmed=True)
        job = _job(paged_at=_NOW - (24 * _HOUR - 60), repaged_at=None)
        result = maybe_repage(job, now=_NOW, transport=fake)
        assert result is False
        assert fake.calls == []

    def test_never_paged_created_25h_ago_initial_page_due(self) -> None:
        fake = _FakeTransport(confirmed=True)
        job = _job(created_at=_NOW - 25 * _HOUR, paged_at=None, repaged_at=None)
        result = maybe_repage(job, now=_NOW, transport=fake)
        assert result is True
        assert len(fake.calls) == 1

    def test_never_paged_created_23h_ago_nothing(self) -> None:
        fake = _FakeTransport(confirmed=True)
        job = _job(created_at=_NOW - 23 * _HOUR, paged_at=None, repaged_at=None)
        result = maybe_repage(job, now=_NOW, transport=fake)
        assert result is False
        assert fake.calls == []

    def test_already_repaged_never_a_third_send_even_far_past_threshold(self) -> None:
        fake = _FakeTransport(confirmed=True)
        job = _job(
            paged_at=_NOW - 100 * _HOUR,
            repaged_at=_NOW - 50 * _HOUR,
        )
        result = maybe_repage(job, now=_NOW, transport=fake)
        assert result is False
        assert fake.calls == []

    def test_closed_job_never_repages(self) -> None:
        fake = _FakeTransport(confirmed=True)
        job = _job(
            status="done",
            paged_at=_NOW - 100 * _HOUR,
            repaged_at=None,
        )
        result = maybe_repage(job, now=_NOW, transport=fake)
        assert result is False
        assert fake.calls == []

    def test_caller_can_tell_initial_from_repage_by_reinspecting_the_same_job(self) -> None:
        """`maybe_repage` returns a bare bool; the caller (T10a's tick)
        determines `store.append_page`'s `kind` by re-checking
        `job.paged_at is None` on the SAME (frozen) job object it passed in
        — this pins that the job's pre-call state alone is sufficient."""
        initial_due_job = _job(created_at=_NOW - 25 * _HOUR, paged_at=None, repaged_at=None)
        assert maybe_repage(initial_due_job, now=_NOW, transport=_FakeTransport(confirmed=True))
        assert initial_due_job.paged_at is None  # frozen; caller infers kind="initial"

        repage_due_job = _job(paged_at=_NOW - 25 * _HOUR, repaged_at=None)
        assert maybe_repage(repage_due_job, now=_NOW, transport=_FakeTransport(confirmed=True))
        assert repage_due_job.paged_at is not None  # caller infers kind="repage"


class TestPushTransport:
    """The push transport order (2026-09-01 first-live-tick lesson): gmk's
    deploy SSH key is READ-ONLY, so the original ``git push -u origin``
    died on the very first production draft. `_push_branch` now goes
    HTTPS-first (credentials via the host's `gh` credential helper — the
    `dispatch/worker` transport precedent) with ssh-origin as the fallback
    for hosts where SSH works and `gh` is unauthenticated."""

    _HTTPS_URL = "https://github.com/sibyl-o/sibyl.git"

    def test_happy_path_pushes_https_never_ssh(self) -> None:
        fake = _FakeRunner()
        open_adjudication_pr(
            "memo body", identity=_IDENTITY, campaign="RSI-A7", outcome="TERMINAL", run_git=fake
        )
        https = fake.calls_matching("git", "push", self._HTTPS_URL)
        assert len(https) == 1
        # refspec form, no --force: the push-then-crash retry race must
        # still fail loud non-fast-forward, exactly as before.
        assert https[0][3].startswith("HEAD:refs/heads/adjudication/RSI-A7/")
        assert "--force" not in https[0]
        assert not fake.calls_matching("git", "push", "-u", "origin")

    def test_https_failure_falls_back_to_ssh_origin(self) -> None:
        fake = _FakeRunner(fail_prefix=("git", "push", self._HTTPS_URL))
        url = open_adjudication_pr(
            "memo body", identity=_IDENTITY, campaign="RSI-A7", outcome="TERMINAL", run_git=fake
        )
        assert url  # the PR was still created via the fallback
        assert fake.calls_matching("git", "push", self._HTTPS_URL)
        ssh = fake.calls_matching("git", "push", "-u", "origin")
        assert len(ssh) == 1

    def test_both_transports_failing_raises_and_cleans_up(self) -> None:
        fake = _FakeRunner(fail_prefix=("git", "push"))
        with pytest.raises(RuntimeError):
            open_adjudication_pr(
                "memo body",
                identity=_IDENTITY,
                campaign="RSI-A7",
                outcome="TERMINAL",
                run_git=fake,
            )
        # Both attempts made, then fail-loud — and the throwaway worktree
        # still tears down via the finally.
        assert fake.calls_matching("git", "push", self._HTTPS_URL)
        assert fake.calls_matching("git", "push", "-u", "origin")
        assert fake.calls_matching("git", "worktree", "remove")

    def test_dual_failure_chains_the_https_diagnostic(self) -> None:
        """Panel F9: on a read-only-key host the ssh error alone misleads —
        the raised (ssh) error must carry the HTTPS failure as its
        __context__ so both appear in one traceback."""
        fake = _FakeRunner(fail_prefix=("git", "push"))
        with pytest.raises(RuntimeError) as excinfo:
            open_adjudication_pr(
                "memo body",
                identity=_IDENTITY,
                campaign="RSI-A7",
                outcome="TERMINAL",
                run_git=fake,
            )
        assert "-u" in str(excinfo.value)  # the ssh attempt is the raised one
        ctx = excinfo.value.__context__
        assert isinstance(ctx, RuntimeError)
        assert self._HTTPS_URL in str(ctx)  # ...and the HTTPS one rides along
