"""C1 (#2514, plan DB-12): one "CI on main" classifier for /cicd and the topbar dot.

Before C1, the hero, the topbar dot, the sparklines, the heatmap and the
offenders each chose runs their own way, so a scheduled job (runner-census,
Release Gate Sync, Nightly) or a skipped dispatcher echo decided "is main
green?" (cicd-01/02/03/04/V01 in the 10-09 panel findings).

Server side: ``_read_cicd_payload`` tags every run with
``{is_ci_main, is_dispatcher, scheduled, skipped}`` and carries ONE ``ci_main``
verdict. These tests drive the helpers directly and the payload with ``gh``
faked at ``asyncio.create_subprocess_exec``, like the existing cicd tests.

Client side: no JS runs in CI (plan §0 rule 7), so the client rules are STATIC
checks over the page and portal.js source: the hero and the dot render the
same server field through one view, skipped is never ok-coloured, the heatmap
keeps its axis, and the offenders and runs table filter on the tag.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[3]
_WORKFLOWS = _REPO / ".github" / "workflows"
_PORTAL = _REPO / "src" / "sibyl" / "monitoring" / "static" / "portal"
_CICD_HTML = _PORTAL / "pages" / "cicd.html"
_PORTAL_JS = _PORTAL / "js" / "portal.js"


# ── fixtures ─────────────────────────────────────────────────────────────────

_IDS = iter(range(26_000_000_000, 27_000_000_000))


def _r(
    wf: str,
    number: int,
    *,
    event: str = "push",
    branch: str = "main",
    status: str = "completed",
    conclusion: str = "success",
    at: str = "2026-10-08T00:01:40Z",
) -> dict[str, Any]:
    """One `gh run list --json` row. gh reports conclusion "" while a run is in flight."""
    return {
        "workflowName": wf,
        "name": wf,
        "number": number,
        "databaseId": next(_IDS),
        "event": event,
        "headBranch": branch,
        "headSha": "8aef907cc5cb21f570def5f48cf53df71ee588d5",
        "status": status,
        "conclusion": conclusion if status == "completed" else "",
        "createdAt": at,
        "startedAt": at,
        "updatedAt": at,
    }


def _capture_runs() -> list[dict[str, Any]]:
    """The shape of the 10-09 capture, newest first: Release Gate Sync #95 (a
    schedule run) is the newest main run, two dispatcher echoes are skipped, and
    CI #5948 is the newest CI push run on main. Numbers other than CI #5948,
    Release Gate Sync #95 and the dispatcher echoes are illustrative."""
    return [
        _r("Release Gate Sync", 95, event="schedule", at="2026-10-09T14:17:00Z"),
        _r("runner-census", 140, event="schedule", at="2026-10-09T14:00:00Z"),
        _r("Nightly", 77, event="schedule", at="2026-10-09T06:00:00Z"),
        _r(
            "Notify red main",
            10480,
            event="workflow_run",
            conclusion="skipped",
            at="2026-10-08T23:10:16Z",
        ),
        _r(
            "CI Fail Dispatcher",
            10670,
            event="workflow_run",
            conclusion="skipped",
            at="2026-10-08T23:10:15Z",
        ),
        _r(
            "CI",
            5950,
            event="pull_request",
            branch="claude/pipehead-2026-10-07",
            conclusion="failure",
            at="2026-10-08T22:00:00Z",
        ),
        _r("CI", 5948, at="2026-10-08T00:01:40Z"),
        _r("Test", 5652, at="2026-10-08T00:01:41Z"),
    ]


def _cited(verdict: dict[str, Any]) -> list[tuple[str, int]]:
    return [(e["workflowName"], e["number"]) for e in verdict["evidence"]]


def _verdict(runs: list[dict[str, Any]], list_error: str | None = None) -> dict[str, Any]:
    from sibyl.monitoring.portal_routes import _compute_ci_main_verdict

    return _compute_ci_main_verdict(runs, list_error)


def _payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runs: list[dict[str, Any]], *, list_rc: int = 0
) -> dict[str, Any]:
    """Run the real `_read_cicd_payload` with gh faked: `gh run list` returns
    `runs` (or fails with `list_rc`); every other gh call returns []."""
    from sibyl.monitoring import portal_routes

    portal_routes._reset_cicd_cache()
    runs_json = json.dumps(runs).encode("utf-8")

    async def fake_exec(*args: Any, **kwargs: Any) -> Any:  # noqa: ARG001
        is_list = "run" in args and "list" in args

        class _Fake:
            returncode = list_rc if is_list else 0

            async def communicate(self) -> tuple[bytes, bytes]:
                if is_list:
                    if list_rc:
                        return (b"", b"HTTP 502: bad gateway\nmore")
                    return (runs_json, b"")
                return (b"[]", b"")

            def kill(self) -> None:
                pass

            async def wait(self) -> int:
                return 0

        return _Fake()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    try:
        return asyncio.run(portal_routes._read_cicd_payload(tmp_path))
    finally:
        portal_routes._reset_cicd_cache()


# ── the main-build and dispatcher sets are the repo's own ────────────────────


def _workflows() -> dict[str, dict[str, Any]]:
    """`name:` → parsed workflow, for every file under .github/workflows/."""
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(_WORKFLOWS.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        out[doc["name"]] = doc
    return out


def _on(doc: dict[str, Any]) -> dict[str, Any]:
    """A workflow's triggers. PyYAML (YAML 1.1) parses the bare key `on` as True."""
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return dict.fromkeys(on)
    assert isinstance(on, dict), doc.get("name")
    return on


class TestWorkflowPins:
    def test_main_builds_are_the_ci_fail_dispatcher_trigger_list(self) -> None:
        from sibyl.monitoring.portal_routes import CI_MAIN_WORKFLOWS

        doc = yaml.safe_load((_WORKFLOWS / "ci-fail-dispatch.yml").read_text(encoding="utf-8"))
        listed = set(_on(doc)["workflow_run"]["workflows"])
        assert listed == set(CI_MAIN_WORKFLOWS) == {"CI", "Test"}

    def test_notify_red_main_pages_the_main_builds_plus_non_push_tripwires(self) -> None:
        # notify-red-main.yml lists ["CI", "Test", "Secret Canary"]. Secret Canary is a
        # weekly/dispatch tripwire, not a build of a main commit, so it is not a main build.
        from sibyl.monitoring.portal_routes import CI_MAIN_WORKFLOWS

        wfs = _workflows()
        listed = set(_on(wfs["Notify red main"])["workflow_run"]["workflows"])
        assert set(CI_MAIN_WORKFLOWS) <= listed
        extras = listed - set(CI_MAIN_WORKFLOWS)
        assert extras == {"Secret Canary"}
        for name in extras:
            assert not set(_on(wfs[name])) & {"push", "pull_request"}, name

    def test_each_main_build_is_a_push_workflow_with_that_name(self) -> None:
        from sibyl.monitoring.portal_routes import CI_MAIN_WORKFLOWS

        wfs = _workflows()
        for name in CI_MAIN_WORKFLOWS:
            assert name in wfs, f"no workflow file is named {name!r}"
            assert "push" in _on(wfs[name]), name

    def test_dispatchers_are_exactly_the_workflow_run_workflows(self) -> None:
        # The classifier tags a dispatcher by its EVENT (workflow_run). Both
        # dispatcher files trigger on workflow_run ONLY, so every run of either one
        # carries event == "workflow_run" and is tagged.
        from sibyl.monitoring.portal_routes import DISPATCHER_WORKFLOWS

        wfs = _workflows()
        on_workflow_run = {n for n, d in wfs.items() if "workflow_run" in _on(d)}
        assert (
            on_workflow_run
            == set(DISPATCHER_WORKFLOWS)
            == {"CI Fail Dispatcher", "Notify red main"}
        )
        for name in on_workflow_run:
            assert set(_on(wfs[name])) == {"workflow_run"}, name

    def test_no_scheduled_workflow_is_a_main_build(self) -> None:
        from sibyl.monitoring.portal_routes import CI_MAIN_WORKFLOWS

        wfs = _workflows()
        scheduled = {n for n, d in wfs.items() if "schedule" in _on(d)}
        assert {"runner-census", "Release Gate Sync", "Nightly"} <= scheduled
        assert not scheduled & set(CI_MAIN_WORKFLOWS)


# ── the classifier ───────────────────────────────────────────────────────────


def _tags(run: dict[str, Any]) -> dict[str, bool]:
    from sibyl.monitoring.portal_routes import _classify_cicd_run

    return _classify_cicd_run(run)


class TestClassifyRun:
    @pytest.mark.parametrize("wf", ["CI", "Test"])
    def test_a_main_push_of_a_main_build_is_ci_main(self, wf: str) -> None:
        assert _tags(_r(wf, 1)) == {
            "is_ci_main": True,
            "is_dispatcher": False,
            "scheduled": False,
            "skipped": False,
        }

    def test_a_manual_dispatch_of_ci_on_main_is_not_ci_main(self) -> None:
        # A workflow_dispatch can run at any ref, an old sha of main included, so it
        # is not "the newest build of main" and may not decide GREEN (GLM, round 1).
        assert _tags(_r("CI", 1, event="workflow_dispatch"))["is_ci_main"] is False

    @pytest.mark.parametrize(
        "event",
        [
            "pull_request",
            "schedule",
            "workflow_dispatch",
            "workflow_run",
            "merge_group",
            "repository_dispatch",
            "",
        ],
    )
    def test_is_ci_main_is_push_only(self, event: str) -> None:
        assert _tags(_r("CI", 1, event=event))["is_ci_main"] is False
        assert _tags(_r("CI", 1, event="push"))["is_ci_main"] is True

    def test_a_run_without_an_event_is_not_ci_main(self) -> None:
        # A positive allowlist fails closed: a row with no event decides nothing.
        run = _r("CI", 1)
        del run["event"]
        assert _tags(run)["is_ci_main"] is False

    def test_a_pull_request_run_is_not_ci_main_even_from_a_branch_named_main(self) -> None:
        # A fork's PR from its own `main` reports headBranch "main".
        assert _tags(_r("CI", 1, event="pull_request"))["is_ci_main"] is False

    def test_a_branch_push_is_not_ci_main(self) -> None:
        assert _tags(_r("CI", 1, branch="claude/x-2026-10-09"))["is_ci_main"] is False

    def test_a_main_push_of_another_workflow_is_not_ci_main(self) -> None:
        # Release Gate Sync also triggers on push to main.
        assert _tags(_r("Release Gate Sync", 1))["is_ci_main"] is False

    @pytest.mark.parametrize("wf", ["runner-census", "Release Gate Sync", "Nightly"])
    def test_a_scheduled_job_is_scheduled_only(self, wf: str) -> None:
        assert _tags(_r(wf, 1, event="schedule")) == {
            "is_ci_main": False,
            "is_dispatcher": False,
            "scheduled": True,
            "skipped": False,
        }

    def test_a_scheduled_run_of_a_main_build_is_not_ci_main(self) -> None:
        tags = _tags(_r("Test", 1, event="schedule"))
        assert tags["scheduled"] is True
        assert tags["is_ci_main"] is False

    @pytest.mark.parametrize("wf", ["CI Fail Dispatcher", "Notify red main"])
    def test_both_dispatchers_are_tagged_by_their_event(self, wf: str) -> None:
        assert _tags(_r(wf, 1, event="workflow_run", conclusion="skipped")) == {
            "is_ci_main": False,
            "is_dispatcher": True,
            "scheduled": False,
            "skipped": True,
        }

    def test_the_dispatcher_tag_is_the_event_not_the_name(self) -> None:
        assert _tags(_r("Some Future Echo", 1, event="workflow_run"))["is_dispatcher"] is True
        assert _tags(_r("CI Fail Dispatcher", 1, event="push"))["is_dispatcher"] is False

    def test_skipped_is_the_conclusion(self) -> None:
        assert _tags(_r("CI", 1, conclusion="skipped"))["skipped"] is True
        assert _tags(_r("CI", 1, conclusion="cancelled"))["skipped"] is False
        assert _tags(_r("CI", 1, status="in_progress"))["skipped"] is False

    def test_falls_back_to_name_when_workflow_name_is_absent(self) -> None:
        run = _r("CI", 1)
        del run["workflowName"]
        assert _tags(run)["is_ci_main"] is True


# ── the verdict ──────────────────────────────────────────────────────────────


class TestCiMainVerdict:
    # Red-first (a): scheduled jobs newest, CI #5948 still decides.
    def test_runner_census_newest_still_cites_ci_5948(self) -> None:
        runs = [
            _r(
                "runner-census",
                141,
                event="schedule",
                conclusion="failure",
                at="2026-10-09T15:00:00Z",
            ),
            *_capture_runs(),
        ]
        v = _verdict(runs)
        assert v["state"] == "green"
        assert _cited(v) == [("CI", 5948), ("Test", 5652)]

    def test_release_gate_sync_newest_still_cites_ci_5948(self) -> None:
        v = _verdict(_capture_runs())
        assert v["state"] == "green"
        assert ("CI", 5948) in _cited(v)
        assert v["workflows"]["CI"]["newest_completed"]["number"] == 5948
        assert v["as_of"] == "2026-10-08T00:01:41Z"
        assert "CI #5948" in v["reason"]

    def test_a_red_ci_is_not_masked_by_a_newer_green_scheduled_run(self) -> None:
        # The latent false GREEN: CI fails on main, then a schedule run passes.
        runs = _capture_runs()
        runs[6]["conclusion"] = "failure"  # CI #5948
        v = _verdict(runs)
        assert v["state"] == "red"
        assert _cited(v) == [("CI", 5948)]
        assert "CI #5948" in v["reason"]

    # Red-first (b): a skipped dispatcher is never green.
    def test_skipped_dispatchers_and_schedule_runs_alone_are_unknown_never_green(self) -> None:
        runs = [r for r in _capture_runs() if r["workflowName"] not in ("CI", "Test")]
        v = _verdict(runs)
        assert v["state"] == "unknown"
        assert v["evidence"] == []
        assert v["as_of"] is None  # neither main build ran: no freshness to show

    def test_a_newer_dispatcher_echo_does_not_mask_a_red_ci(self) -> None:
        # 10-07 19:33Z: the dot read "CI ✓" off Notify red main #10471 while CI #5943 was red.
        runs = [
            _r("Notify red main", 10471, event="workflow_run", at="2026-10-07T19:33:05Z"),
            _r(
                "CI Fail Dispatcher",
                10665,
                event="workflow_run",
                conclusion="skipped",
                at="2026-10-07T19:33:04Z",
            ),
            _r("CI", 5943, conclusion="failure", at="2026-10-07T19:20:00Z"),
            _r("Test", 5641, at="2026-10-07T19:20:01Z"),
        ]
        v = _verdict(runs)
        assert v["state"] == "red"
        assert _cited(v) == [("CI", 5943)]

    # Must-pass controls.
    def test_a_failing_newest_ci_is_red_and_cites_it(self) -> None:
        runs = [_r("CI", 5951, conclusion="failure", at="2026-10-09T16:00:00Z"), *_capture_runs()]
        v = _verdict(runs)
        assert v["state"] == "red"
        assert _cited(v) == [("CI", 5951)]
        assert v["evidence"][0]["conclusion"] == "failure"

    def test_a_failing_newest_test_is_red_and_cites_it(self) -> None:
        runs = [_r("Test", 5653, conclusion="failure", at="2026-10-09T16:00:00Z"), *_capture_runs()]
        v = _verdict(runs)
        assert v["state"] == "red"
        assert _cited(v) == [("Test", 5653)]

    def test_both_failing_cites_both(self) -> None:
        runs = [
            _r("CI", 5951, conclusion="failure", at="2026-10-09T16:00:00Z"),
            _r("Test", 5653, conclusion="timed_out", at="2026-10-09T16:00:01Z"),
            *_capture_runs(),
        ]
        v = _verdict(runs)
        assert v["state"] == "red"
        assert _cited(v) == [("CI", 5951), ("Test", 5653)]

    @pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
    def test_every_failing_conclusion_is_red(self, conclusion: str) -> None:
        runs = [_r("CI", 5951, conclusion=conclusion, at="2026-10-09T16:00:00Z"), *_capture_runs()]
        assert _verdict(runs)["state"] == "red"

    def test_an_in_flight_ci_is_running_and_cites_it(self) -> None:
        runs = [_r("CI", 5951, status="in_progress", at="2026-10-09T16:00:00Z"), *_capture_runs()]
        v = _verdict(runs)
        assert v["state"] == "running"
        assert _cited(v) == [("CI", 5951)]
        assert v["workflows"]["CI"]["in_flight"]["number"] == 5951

    @pytest.mark.parametrize("status", ["in_progress", "queued", "waiting", "requested", "pending"])
    def test_every_in_flight_status_is_running(self, status: str) -> None:
        runs = [_r("Test", 5653, status=status, at="2026-10-09T16:00:00Z"), *_capture_runs()]
        assert _verdict(runs)["state"] == "running"

    def test_running_cites_the_newest_run_in_flight(self) -> None:
        runs = [
            _r("CI", 5952, status="queued", at="2026-10-09T16:05:00Z"),
            _r("CI", 5951, status="in_progress", at="2026-10-09T16:00:00Z"),
            *_capture_runs(),
        ]
        assert _cited(_verdict(runs)) == [("CI", 5952)]

    def test_a_run_without_a_timestamp_sorts_last_and_does_not_crash(self) -> None:
        undated = _r("CI", 5900, conclusion="failure")
        undated["createdAt"] = None
        v = _verdict([*_capture_runs(), undated])
        assert v["state"] == "green"
        assert _cited(v) == [("CI", 5948), ("Test", 5652)]

    def test_no_ci_runs_is_unknown_not_green(self) -> None:
        v = _verdict([])
        assert v["state"] == "unknown"
        assert v["evidence"] == []
        assert v["as_of"] is None

    def test_only_ci_and_no_test_is_unknown_not_green(self) -> None:
        runs = [r for r in _capture_runs() if r["workflowName"] != "Test"]
        v = _verdict(runs)
        assert v["state"] == "unknown"
        assert "Test" in v["reason"]

    def test_only_test_and_no_ci_is_unknown_not_green(self) -> None:
        runs = [r for r in _capture_runs() if r["workflowName"] != "CI"]
        v = _verdict(runs)
        assert v["state"] == "unknown"
        assert "CI" in v["reason"]

    @pytest.mark.parametrize(
        ("missing", "known", "stamp"),
        [
            ("Test", "CI #5948", "2026-10-08T00:01:40Z"),
            ("CI", "Test #5652", "2026-10-08T00:01:41Z"),
        ],
    )
    def test_a_missing_workflow_keeps_the_known_workflows_freshness(
        self, missing: str, known: str, stamp: str
    ) -> None:
        # Unknown because one main build is missing: the dot's tooltip still says
        # when the other one last passed, and names it (Kimi/GLM, round 1).
        runs = [r for r in _capture_runs() if r["workflowName"] != missing]
        v = _verdict(runs)
        assert v["state"] == "unknown"
        assert v["as_of"] == stamp
        assert v["evidence"] == []  # the known run did not decide the verdict
        assert f"no completed main {missing} run in the window" in v["reason"]
        assert f"{known} passed" in v["reason"]

    # GLM (round 1): a manual dispatch at an old ref decides nothing, in either direction.
    def test_a_newer_manual_dispatch_pass_does_not_mask_a_red_push(self) -> None:
        runs = _capture_runs()
        runs[6]["conclusion"] = "failure"  # CI #5948, the newest CI push on main
        dispatch = _r("CI", 5951, event="workflow_dispatch", at="2026-10-09T16:00:00Z")
        v = _verdict([dispatch, *runs])
        assert v["state"] == "red"
        assert _cited(v) == [("CI", 5948)]

    def test_a_newer_manual_dispatch_failure_does_not_redden_a_green_push(self) -> None:
        dispatch = _r(
            "Test", 5653, event="workflow_dispatch", conclusion="failure", at="2026-10-09T16:00:00Z"
        )
        v = _verdict([dispatch, *_capture_runs()])
        assert v["state"] == "green"
        assert _cited(v) == [("CI", 5948), ("Test", 5652)]

    def test_a_manual_dispatch_in_flight_is_not_running(self) -> None:
        dispatch = _r(
            "CI", 5951, event="workflow_dispatch", status="in_progress", at="2026-10-09T16:00:00Z"
        )
        v = _verdict([dispatch, *_capture_runs()])
        assert v["state"] == "green"
        assert v["workflows"]["CI"]["in_flight"] is None

    def test_manual_dispatches_alone_are_unknown_never_green(self) -> None:
        runs = [
            _r("CI", 5951, event="workflow_dispatch", at="2026-10-09T16:00:00Z"),
            _r("Test", 5653, event="workflow_dispatch", at="2026-10-09T16:00:01Z"),
        ]
        v = _verdict(runs)
        assert v["state"] == "unknown"
        assert v["as_of"] is None

    def test_red_beats_running(self) -> None:
        # A fix is building, but main is red until it passes.
        runs = [
            _r("CI", 5952, status="in_progress", at="2026-10-09T16:05:00Z"),
            _r("CI", 5951, conclusion="failure", at="2026-10-09T16:00:00Z"),
            *_capture_runs(),
        ]
        v = _verdict(runs)
        assert v["state"] == "red"
        assert _cited(v) == [("CI", 5951)]

    def test_running_beats_unknown(self) -> None:
        runs = [
            _r("Test", 5653, status="in_progress", at="2026-10-09T16:00:00Z"),
            *[r for r in _capture_runs() if r["workflowName"] != "Test"],
        ]
        assert _verdict(runs)["state"] == "running"

    def test_red_beats_unknown(self) -> None:
        runs = [_r("CI", 5951, conclusion="failure", at="2026-10-09T16:00:00Z")]
        assert _verdict(runs)["state"] == "red"

    @pytest.mark.parametrize(
        "conclusion", ["cancelled", "skipped", "neutral", "action_required", "stale"]
    )
    def test_a_cancelled_or_skipped_run_decides_nothing(self, conclusion: str) -> None:
        newer = _r("CI", 5951, conclusion=conclusion, at="2026-10-09T16:00:00Z")
        v = _verdict([newer, *_capture_runs()])
        assert v["state"] == "green"
        assert _cited(v) == [("CI", 5948), ("Test", 5652)]

    def test_a_cancelled_run_does_not_hide_an_older_failure(self) -> None:
        runs = _capture_runs()
        runs[6]["conclusion"] = "failure"  # CI #5948
        v = _verdict([_r("CI", 5951, conclusion="cancelled", at="2026-10-09T16:00:00Z"), *runs])
        assert v["state"] == "red"
        assert _cited(v) == [("CI", 5948)]

    def test_only_the_newest_completed_run_counts(self) -> None:
        runs = [*_capture_runs(), _r("CI", 5940, conclusion="failure", at="2026-10-07T10:00:00Z")]
        assert _verdict(runs)["state"] == "green"

    def test_an_in_flight_run_older_than_the_newest_verdict_is_not_running(self) -> None:
        runs = [*_capture_runs(), _r("CI", 5940, status="queued", at="2026-10-07T10:00:00Z")]
        assert _verdict(runs)["state"] == "green"

    def test_newest_is_by_created_at_not_by_list_position(self) -> None:
        runs = [*_capture_runs(), _r("CI", 5951, conclusion="failure", at="2026-10-09T16:00:00Z")]
        v = _verdict(runs)
        assert v["state"] == "red"
        assert _cited(v) == [("CI", 5951)]

    def test_a_pr_branch_failure_never_reddens_main(self) -> None:
        runs = [
            _r(
                "CI",
                5951,
                event="pull_request",
                branch="claude/x",
                conclusion="failure",
                at="2026-10-09T16:00:00Z",
            ),
            _r("Test", 5653, branch="claude/x", conclusion="failure", at="2026-10-09T16:00:01Z"),
            *_capture_runs(),
        ]
        assert _verdict(runs)["state"] == "green"

    def test_a_gh_list_error_is_unknown_never_green(self) -> None:
        v = _verdict(_capture_runs(), "gh run list: timeout")
        assert v["state"] == "unknown"
        assert v["list_error"] == "gh run list: timeout"
        assert "gh run list: timeout" in v["reason"]
        assert v["evidence"] == []
        assert v["as_of"] is None  # an unreadable list shows no freshness at all


class TestPayload:
    def test_every_run_is_tagged_and_the_payload_carries_one_verdict(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        p = _payload(monkeypatch, tmp_path, _capture_runs())
        tags = {(r["workflowName"], r["number"]): r for r in p["recent_runs"]}
        assert len(tags) == 8
        for r in p["recent_runs"]:
            assert {"is_ci_main", "is_dispatcher", "scheduled", "skipped"} <= set(r)
        assert tags[("CI", 5948)]["is_ci_main"] is True
        assert tags[("CI", 5950)]["is_ci_main"] is False  # the PR run
        assert tags[("Release Gate Sync", 95)]["scheduled"] is True
        assert tags[("Notify red main", 10480)]["is_dispatcher"] is True
        assert tags[("CI Fail Dispatcher", 10670)]["skipped"] is True
        assert p["ci_main"]["state"] == "green"

    def test_payload_verdict_with_runner_census_newest_cites_ci_5948(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        runs = [
            _r(
                "runner-census",
                141,
                event="schedule",
                conclusion="failure",
                at="2026-10-09T15:00:00Z",
            ),
            *_capture_runs(),
        ]
        p = _payload(monkeypatch, tmp_path, runs)
        assert p["ci_main"]["state"] == "green"
        assert _cited(p["ci_main"]) == [("CI", 5948), ("Test", 5652)]

    def test_payload_gh_failure_is_unknown_never_green(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        p = _payload(monkeypatch, tmp_path, _capture_runs(), list_rc=1)
        assert p["recent_runs"] == []
        assert p["ci_main"]["state"] == "unknown"
        assert p["ci_main"]["list_error"].startswith("gh run list: rc=1")

    def test_payload_with_no_runs_is_unknown(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        p = _payload(monkeypatch, tmp_path, [])
        assert p["ci_main"]["state"] == "unknown"
        assert p["ci_main"]["list_error"] is None

    def test_payload_a_manual_dispatch_is_tagged_and_decides_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        runs = _capture_runs()
        runs[6]["conclusion"] = "failure"  # CI #5948, the newest CI push on main
        dispatch = _r("CI", 5951, event="workflow_dispatch", at="2026-10-09T16:00:00Z")
        p = _payload(monkeypatch, tmp_path, [dispatch, *runs])
        tags = {(r["workflowName"], r["number"]): r for r in p["recent_runs"]}
        assert tags[("CI", 5951)]["is_ci_main"] is False
        assert p["ci_main"]["state"] == "red"
        assert _cited(p["ci_main"]) == [("CI", 5948)]

    @pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
    def test_payload_rollups_count_every_failing_conclusion_the_verdict_does(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, conclusion: str
    ) -> None:
        # DeepSeek/GLM/Kimi/OpenAI (round 1): a startup_failure turned the hero RED
        # while the fails pill, the 24h count and the heatmap all read 0 failures.
        from datetime import UTC, datetime, timedelta

        at = (datetime.now(UTC) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        runs = [_r("CI", 5951, conclusion=conclusion, at=at), _r("Test", 5653, at=at)]
        p = _payload(monkeypatch, tmp_path, runs)
        assert p["ci_main"]["state"] == "red"
        assert p["dispatcher_split"]["real"] == 1
        stats = {s["name"]: s for s in p["workflow_stats"]}
        assert stats["CI"]["fail_24h"] == 1
        assert sum(b["fail"] for b in p["hourly_buckets"]) == 1


# ── heatmap activity and the fails split read the same tags ──────────────────


class TestRollupsReadTheTags:
    _NOW = 1_791_900_000.0  # a fixed clock

    def _at(self, hours_ago: float) -> str:
        from datetime import UTC, datetime

        return datetime.fromtimestamp(self._NOW - hours_ago * 3600, UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    def test_skipped_dispatcher_echoes_are_not_heatmap_activity(self) -> None:
        # cicd-04: hour_ago 15 held 5 runs, 4 of them skipped dispatcher echoes.
        from sibyl.monitoring.portal_routes import _compute_hourly_buckets

        at = self._at(15.2)
        runs = [
            _r("Notify red main", 1, event="workflow_run", conclusion="skipped", at=at),
            _r("CI Fail Dispatcher", 2, event="workflow_run", conclusion="skipped", at=at),
            _r("Notify red main", 3, event="workflow_run", conclusion="skipped", at=at),
            _r("CI Fail Dispatcher", 4, event="workflow_run", conclusion="skipped", at=at),
            _r("runner-census", 135, event="schedule", at=at),
        ]
        b = _compute_hourly_buckets(runs, self._NOW)[15]
        assert b == {
            "hour_ago": 15,
            "runs": 1,
            "success": 1,
            "fail": 0,
            "in_flight": 0,
            "skipped": 4,
        }

    def test_an_hour_of_only_skipped_runs_is_not_active(self) -> None:
        from sibyl.monitoring.portal_routes import _compute_hourly_buckets

        runs = [
            _r("Notify red main", 1, event="workflow_run", conclusion="skipped", at=self._at(2.5))
        ]
        b = _compute_hourly_buckets(runs, self._NOW)[2]
        assert (b["runs"], b["success"], b["skipped"]) == (0, 0, 1)

    def test_the_fails_split_counts_dispatchers_by_event(self) -> None:
        from sibyl.monitoring.portal_routes import _compute_dispatcher_split

        at = self._at(1)
        runs = [
            _r("Some Future Echo", 1, event="workflow_run", conclusion="failure", at=at),
            _r("CI Fail Dispatcher", 2, event="workflow_run", conclusion="failure", at=at),
            _r("CI", 3, conclusion="failure", at=at),
        ]
        assert _compute_dispatcher_split(runs, self._NOW) == {
            "real": 1,
            "dispatcher": 2,
            "cancelled": 0,
        }

    @pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
    def test_the_fails_split_counts_every_failing_conclusion(self, conclusion: str) -> None:
        from sibyl.monitoring.portal_routes import _compute_dispatcher_split

        at = self._at(1)
        runs = [
            _r("CI", 3, conclusion=conclusion, at=at),
            _r("CI Fail Dispatcher", 2, event="workflow_run", conclusion=conclusion, at=at),
        ]
        assert _compute_dispatcher_split(runs, self._NOW) == {
            "real": 1,
            "dispatcher": 1,
            "cancelled": 0,
        }

    @pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
    def test_every_failing_conclusion_is_a_heatmap_fail(self, conclusion: str) -> None:
        from sibyl.monitoring.portal_routes import _compute_hourly_buckets

        runs = [_r("CI", 5951, conclusion=conclusion, at=self._at(0.5))]
        b = _compute_hourly_buckets(runs, self._NOW)[0]
        assert (b["runs"], b["success"], b["fail"], b["in_flight"]) == (1, 0, 1, 0)

    @pytest.mark.parametrize("status", ["in_progress", "queued", "waiting", "requested", "pending"])
    def test_every_in_flight_status_is_heatmap_in_flight(self, status: str) -> None:
        # The verdict's in-flight set: a `waiting` run is RUNNING for the hero, so its
        # hour is in flight, never painted ok with zero successes (GLM, round 1).
        from sibyl.monitoring.portal_routes import _compute_hourly_buckets

        runs = [_r("CI", 5951, status=status, at=self._at(0.5))]
        b = _compute_hourly_buckets(runs, self._NOW)[0]
        assert (b["runs"], b["success"], b["fail"], b["in_flight"]) == (1, 0, 0, 1)


# ── client rules: static checks over the page source ─────────────────────────


def _block(src: str, anchor: str) -> str:
    """Cut the `{...}` block that follows the UNIQUE `anchor` out of the source,
    by brace counting."""
    assert src.count(anchor) == 1, f"{anchor!r} is not unique ({src.count(anchor)})"
    start = src.index(anchor)
    i = src.index("{", start + len(anchor) - 1)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start : j + 1]
    raise AssertionError(f"unbalanced braces after {anchor!r}")


def _html() -> str:
    return _CICD_HTML.read_text(encoding="utf-8")


def _js() -> str:
    return _PORTAL_JS.read_text(encoding="utf-8")


class TestClientReadsTheServerVerdict:
    # Red-first (c): the dot and the hero read the same server field.
    def test_the_hero_renders_the_server_verdict(self) -> None:
        html = _html()
        hero = _block(html, "function renderHero(p, fetchErr) {")
        assert "const view = App.ciMainView(p.ci_main);" in hero
        assert "state = view.state" in hero
        assert "headBranch" not in hero
        assert "mainCandidate" not in html

    def test_the_topbar_dot_renders_the_server_verdict(self) -> None:
        dot = _block(_js(), "async _refreshCiHealth() {")
        assert "const view = this.ciMainView(data && data.ci_main);" in dot
        assert 'dot.className = "conn-dot " + view.dot;' in dot
        assert "txt.textContent = view.label;" in dot
        assert "headBranch" not in dot
        assert "recent_runs" not in dot

    def test_the_dot_and_the_hero_share_one_view(self) -> None:
        js = _js()
        assert js.count("ciMainView(ci) {") == 1
        assert _html().count("App.ciMainView(") == 1
        assert js.count("this.ciMainView(") == 1

    def test_the_view_reads_green_only_from_a_green_verdict(self) -> None:
        view = _block(_js(), "ciMainView(ci) {")
        assert 'const state = ci && typeof ci.state === "string" ? ci.state : "unknown";' in view
        assert view.count('"GREEN"') == 1
        assert re.search(
            r'if \(state === "green"\) return \{ state: "GREEN", cls: "ok", dot: "live", label: "CI ✓"',
            view,
        )
        assert re.search(
            r'if \(state === "red"\) return \{ state: "RED", cls: "fail", dot: "dead"', view
        )
        assert re.search(
            r'if \(state === "running"\) return \{ state: "RUNNING", cls: "accruing", dot: "warn"',
            view,
        )
        # Anything else (missing, malformed, unknown) falls through to UNKNOWN.
        last_return = view[view.rindex("return {") :]
        assert 'state: "UNKNOWN"' in last_return
        assert 'label: "CI ?"' in last_return

    # The topbar dot paints view.dot; the hero paints view.cls (its colour).
    _DOT_OF_HERO_CLASS = {"ok": "live", "fail": "dead", "accruing": "warn", "mute": ""}

    @staticmethod
    def _arms(expr: str) -> tuple[str | None, list[str]]:
        """`"x"` → (None, ["x"]); `cond ? "a" : "b"` → ("cond", ["a", "b"])."""
        m = re.fullmatch(r'(\w+) \? "(\w*)" : "(\w*)"', expr)
        if m:
            return m.group(1), [m.group(2), m.group(3)]
        m = re.fullmatch(r'"(\w*)"', expr)
        assert m, expr
        return None, [m.group(1)]

    def test_every_view_dot_is_the_dot_of_its_hero_colour(self) -> None:
        # "dot == hero" for colour as well as state: each hero class has ONE dot
        # class, ternary arm by ternary arm. Round 1 (Grok, DeepSeek, GLM): on a gh
        # error the hero read UNKNOWN in red while the dot stayed grey.
        view = _block(_js(), "ciMainView(ci) {")
        expr = r'(?:\w+ \? "\w*" : "\w*"|"\w*")'
        pairs = re.findall(rf"cls: ({expr}), dot: ({expr})", view)
        assert len(pairs) == view.count("return {") == 4
        for cls_expr, dot_expr in pairs:
            cls_cond, cls_arms = self._arms(cls_expr)
            dot_cond, dot_arms = self._arms(dot_expr)
            assert dot_cond == cls_cond, (cls_expr, dot_expr)
            assert dot_arms == [self._DOT_OF_HERO_CLASS[c] for c in cls_arms], (cls_expr, dot_expr)

    def test_the_unknown_view_is_red_only_when_unreadable(self) -> None:
        view = _block(_js(), "ciMainView(ci) {")
        last_return = view[view.rindex("return {") :]
        assert "const unreadable = !!(ci && ci.list_error);" in view
        assert 'cls: unreadable ? "fail" : "mute", dot: unreadable ? "dead" : ""' in last_return

    def test_the_unknown_view_keeps_the_servers_freshness(self) -> None:
        # A missing workflow is unknown, but the server's as_of still says when the
        # other main build last passed; the view passes it to the dot's tooltip.
        view = _block(_js(), "ciMainView(ci) {")
        last_return = view[view.rindex("return {") :]
        assert re.search(r"reason, at \};", last_return)
        assert "at: null" not in view


class TestClientPanelsReadTheTags:
    def test_a_sparkline_cell_is_ok_only_for_a_success(self) -> None:
        spark = _block(_html(), "function bootSparklines(p) {")
        assert (
            'const cellCls = (concl === "failure" || concl === "timed_out" || concl === "startup_failure") '
            '? "fail" : (concl === "success") ? "ok" : "mute";'
        ) in spark

    def test_every_client_fail_filter_counts_the_verdicts_failing_conclusions(self) -> None:
        # Sparkline cells, the hero's fallback fails count and the offenders each
        # count a failed run; each counts every conclusion the verdict calls red.
        from sibyl.monitoring.portal_routes import _CICD_FAIL

        lines = [line for line in _html().splitlines() if '=== "timed_out"' in line]
        assert len(lines) == 3
        for line in lines:
            for conclusion in sorted(_CICD_FAIL):
                assert f'=== "{conclusion}"' in line, line

    def test_a_24h_count_with_no_success_is_not_ok(self) -> None:
        spark = _block(_html(), "function bootSparklines(p) {")
        assert (
            'const r24Cls = s.fail_24h > 0 ? "warn" : s.success_24h > 0 ? "ok" : "mute";' in spark
        )

    def test_the_heatmap_keeps_its_axis_after_load(self) -> None:
        heat = _block(_html(), "function bootHeatmap(p) {")
        loaded = heat[heat.index("const ordered = buckets.slice().reverse();") :]
        assert '" · oldest left · newest right"' in loaded
        assert "skipped not counted" in loaded

    def test_the_heatmap_tooltip_shows_skipped(self) -> None:
        heat = _block(_html(), "function bootHeatmap(p) {")
        assert '(b.skipped || 0) + " skipped"' in heat

    def test_offenders_exclude_dispatchers_by_tag_and_count_runs(self) -> None:
        html = _html()
        off = _block(html, "function bootRepeatOffenders(p) {")
        assert (
            "const failedRuns = runs.filter(r => !r.is_dispatcher && "
            '(r.conclusion === "failure" || r.conclusion === "timed_out" || r.conclusion === "startup_failure"));'
        ) in off
        assert "4 · Repeat-offender failing runs" in html
        assert "failing jobs" not in html.lower()
        assert "CI is green" not in off  # no failed runs is not a verdict on main

    def test_offenders_never_mix_main_and_branch_failures(self) -> None:
        off = _block(_html(), "function bootRepeatOffenders(p) {")
        assert (
            'const scope = (r.headBranch === "main" && r.event !== "pull_request") ? "main" : "branches";'
            in off
        )
        assert 'const key = wf + " · " + scope;' in off
        assert 'label: "Scope"' in off

    def test_the_runs_table_hides_dispatchers_by_tag(self) -> None:
        html = _html()
        table = _block(html, "function bootRunsTable(p) {")
        assert "const noiseRuns = allRuns.filter(r => r.is_dispatcher);" in table
        assert "allRuns.filter(r => !r.is_dispatcher)" in table
        # No client copy of the dispatcher list to drift from the server's.
        assert '"CI Fail Dispatcher"' not in html
