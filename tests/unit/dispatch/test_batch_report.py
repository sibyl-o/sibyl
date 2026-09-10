"""``sibyl dispatch batch-report`` — the daily batch, offline.

A scripted gh runner (the ``automerge.GhRunner`` shape, extended from
``test_draft_sweep._FakeGh``) drives every gh path; the verdict truth table
is exhaustive; the CLI is driven through Typer's runner including ``--post``
against a fake transport. The invariant under test throughout: the tool
computes a verdict and never issues ``gh pr merge`` / ``ready`` / ``comment``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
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
    VERDICT_HOLD,
    VERDICT_MERGE,
    build_report,
    ci_state,
    decide,
    is_autodev_pr,
    panel_state,
    parse_review_marker,
    post_report,
    render_markdown,
    render_text,
    tasks_by_pr_number,
)
from sibyl.dispatch.reconcile import Check

NOW = datetime(2026, 9, 10, 13, 0, tzinfo=UTC)
HEAD = "0123456789abcdef0123456789abcdef01234567"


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
        comments_by_pr: dict[int, list[str] | None] | None = None,
    ) -> None:
        self.list_payload = list_payload
        self.files_by_pr = files_by_pr or {}
        self.checks_by_pr = checks_by_pr or {}
        self.comments_by_pr = comments_by_pr or {}
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ["pr", "list"]:
            if self.list_payload is None:
                return 1, "", "boom"
            return 0, json.dumps(self.list_payload), ""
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
            return 0, json.dumps({"comments": [{"body": b} for b in bodies]}), ""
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


class TestPanelState:
    def test_absent(self) -> None:
        assert panel_state(["just a human comment"], HEAD) == PANEL_ABSENT
        assert panel_state([], HEAD) == PANEL_ABSENT

    def test_unknown_when_unreadable_or_full_page(self) -> None:
        assert panel_state(None, HEAD) == PANEL_UNKNOWN
        assert panel_state(["x"] * 100, HEAD) == PANEL_UNKNOWN

    def test_posted(self) -> None:
        assert panel_state(["hi", _marker()], HEAD) == PANEL_POSTED

    def test_stale_sha(self) -> None:
        assert panel_state([_marker(sha="deadbeefcafe")], HEAD) == PANEL_STALE
        assert panel_state([_marker(sha="unknown")], HEAD) == PANEL_STALE

    def test_inconsistent(self) -> None:
        assert panel_state([_marker(consistent="0")], HEAD) == PANEL_INCONSISTENT

    def test_degraded_statuses(self) -> None:
        assert panel_state([_marker(status="panel_failed")], HEAD) == "degraded:panel_failed"
        assert panel_state([_marker(status="skipped_too_large")], HEAD) == (
            "degraded:skipped_too_large"
        )

    def test_legacy_v1_marker_is_not_a_pass(self) -> None:
        legacy = "<!-- review: critical=0 high=0 medium=0 low=0 -->"
        assert panel_state([legacy], HEAD) == "degraded:legacy_marker"

    def test_request_changes_is_not_a_pass(self) -> None:
        assert panel_state([_marker(verdict="request_changes")], HEAD) == (
            "not_approved:request_changes"
        )

    def test_newest_marker_wins(self) -> None:
        assert panel_state([_marker(sha="deadbeefcafe"), _marker()], HEAD) == PANEL_POSTED
        assert panel_state([_marker(), _marker(sha="deadbeefcafe")], HEAD) == PANEL_STALE

    def test_parse_marker_fields(self) -> None:
        assert parse_review_marker("no marker") is None
        fields = parse_review_marker(_marker(low="3"))
        assert fields is not None and fields["low"] == "3" and fields["status"] == "posted"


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
        assert [r.number for r in rep.rows] == [10, 11, 14]
        assert rep.older == [12]
        by = {r.number: r for r in rep.rows}
        assert by[10].verdict == VERDICT_MERGE and by[10].classification == SAFE
        assert by[10].dispatch_id == 45 and by[10].task_class == "docs"
        assert by[10].task_source == "docs/superpowers/plans/p.md"
        assert by[10].age_hours == pytest.approx(3.0)
        assert by[11].verdict == VERDICT_HOLD and "paths:needs_human" in by[11].reason
        assert by[11].task_class == "code" and by[11].task_source is None
        # #14: unreadable files → unknown paths, red CI, stale panel — all three named
        assert by[14].verdict == VERDICT_HOLD
        assert by[14].classification == "unknown"
        assert "paths:unknown" in by[14].reason and "ci:red" in by[14].reason
        assert f"panel:{PANEL_STALE}" in by[14].reason
        assert by[14].dispatch_id is None
        assert rep.n_merge == 1 and rep.n_hold == 2
        # THE invariant: nothing mutating was ever issued.
        assert gh.mutating_calls() == []

    def test_window_zero_includes_everything(self) -> None:
        gh = _FakeGh([_pr(12, created="2026-09-01T10:00:00Z", updated="2026-09-01T10:00:00Z")])
        rep = build_report(gh_runner=gh, tasks=None, now=NOW, since_hours=0)
        assert rep is not None and [r.number for r in rep.rows] == [12] and rep.older == []

    def test_unparseable_updated_at_stays_visible(self) -> None:
        gh = _FakeGh([_pr(12, updated="garbage")])
        rep = build_report(gh_runner=gh, tasks=None, now=NOW, since_hours=24.0)
        assert rep is not None and [r.number for r in rep.rows] == [12]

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
            "## autodev batch — 2026-09-10 13:00 UTC · window 24h · 2 PR(s): 1 merge / 1 hold"
        )
        assert "| PR | title | age | paths | CI | panel | task | verdict |" in md
        assert (
            "| #10 | dispatch 45: sync README | 3h | safe | green | posted | d45 · docs | **merge** |"
            in md
        )
        assert "touch \\| risk" in md  # pipe escaped inside the table
        assert "- #10 verdict: merge" in md
        assert "- #11 verdict: hold: paths:needs_human" in md
        assert "Older open autodev PR(s)" in md and "#12" in md
        assert "This report never merges" in md

    def test_text(self) -> None:
        txt = render_text(self._report())
        assert "#10 MERGE" in txt and "#11 HOLD — paths:needs_human" in txt
        assert "https://github.com/sibyl-o/sibyl/pull/10" in txt
        assert "Older, no activity in window: #12" in txt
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
