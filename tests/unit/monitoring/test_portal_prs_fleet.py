"""The /prs fleet model (DB-16 "PRS": prs-01, prs-02, prs-03, prs-V01).

The page used to trust gh's ``mergeable`` (conflict-free, not merge-ready), key staleness
on ``updatedAt`` (a bulk label touch moves it), count conflicting DRAFTS as a BREACH, and
shell out once per concurrent cold request. These tests fake gh at
``asyncio.create_subprocess_exec`` (no network) and pin, in order:

* mergeable == mergeStateStatus CLEAN on a non-draft; drafts are never mergeable or
  blocked, and only a non-draft conflict or a non-draft red CI raises BREACH;
* a PR's CI is green only when every REQUIRED check (branch protection) is present and
  passing, and an unreadable required set says "unknown" instead of green;
* staleness keys on the newer of the head commit's committedDate and the PR's creation;
* concurrent cold requests share ONE ``gh pr list`` spawn.

The last class is static checks over ``prs.html`` source text (no JS runs in CI); what
they cannot see (the rendered DOM) is verified with ``--panels``.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring import portal_routes

REPO_ROOT = Path(__file__).resolve().parents[3]
PRS_HTML = REPO_ROOT / "src/sibyl/monitoring/static/portal/pages/prs.html"

REQUIRED = ["lint", "typecheck", "test (non-domains-1, 1)"]
NOW = datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _check(name: str, conclusion: str = "SUCCESS", status: str = "COMPLETED") -> dict[str, Any]:
    return {"__typename": "CheckRun", "name": name, "conclusion": conclusion, "status": status}


def _all_required_green() -> list[dict[str, Any]]:
    return [_check(n) for n in REQUIRED] + [_check("workflow-lint")]


def _pr(
    number: int,
    *,
    draft: bool = False,
    mergeable: str = "MERGEABLE",
    merge_state: str = "CLEAN",
    checks: list[dict[str, Any]] | None = None,
    created: datetime | None = None,
    updated: datetime | None = None,
    head: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """One open PR as ``gh pr list --json`` returns it, plus its head-commit GraphQL node."""
    oid = f"{number:040x}"
    row = {
        "number": number,
        "title": f"pr {number}",
        "isDraft": draft,
        "state": "OPEN",
        "headRefName": f"claude/pr-{number}",
        "baseRefName": "main",
        "headRefOid": oid,
        "author": {"login": "raold"},
        "createdAt": _iso(created or NOW - timedelta(days=2)),
        "updatedAt": _iso(updated or NOW - timedelta(hours=1)),
        "additions": 1,
        "deletions": 0,
        "statusCheckRollup": _all_required_green() if checks is None else checks,
        "reviewDecision": "REVIEW_REQUIRED",
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "url": f"https://example/{number}",
    }
    node = {
        "number": number,
        "headRefOid": oid,
        "commits": {
            "nodes": [
                {"commit": {"oid": oid, "committedDate": _iso(head or NOW - timedelta(hours=1))}}
            ]
        },
    }
    return row, node


class _Proc:
    def __init__(self, rc: int, out: bytes, err: bytes, delay: float) -> None:
        self.returncode = rc
        self._out, self._err, self._delay = out, err, delay

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._out, self._err

    def kill(self) -> None:
        pass

    async def wait(self) -> int:
        return self.returncode


_OK = object()


class _FakeGh:
    """Stands in for ``asyncio.create_subprocess_exec`` for the fleet's three gh reads.

    ``required``: the branch-protection body (default: ``REQUIRED`` as ``contexts``), or
    ``None`` for a failed read (rc 1). ``heads``: ``_OK`` to answer from each PR's node,
    or ``None`` for a failed read. Any other command is a test bug and raises, so
    nothing here reaches a network."""

    def __init__(
        self,
        prs: list[tuple[dict[str, Any], dict[str, Any]]],
        *,
        required: object = _OK,
        heads: object = _OK,
        delay: float = 0.0,
        pr_list_missing: bool = False,
    ) -> None:
        self.rows = [r for r, _ in prs]
        self.nodes = [n for _, n in prs]
        self.required = (
            {"strict": False, "contexts": list(REQUIRED), "checks": []}
            if required is _OK
            else required
        )
        self.heads = heads
        self.delay = delay
        self.pr_list_missing = pr_list_missing
        self.spawns: Counter[str] = Counter()
        self.argv: dict[str, tuple[str, ...]] = {}

    @classmethod
    def required_fails(cls, prs, **kw):  # type: ignore[no-untyped-def]
        return cls(prs, required=None, **kw)

    async def __call__(self, *argv: str, **_kw: Any) -> _Proc:
        assert argv[0] == "gh", argv
        if argv[1:3] == ("pr", "list"):
            kind = "pr_list"
        elif argv[1:3] == ("api", "graphql"):
            kind = "head_dates"
        elif argv[1] == "api" and argv[2].endswith(
            "/branches/main/protection/required_status_checks"
        ):
            kind = "required"
        else:
            raise AssertionError(f"unexpected gh call: {argv}")
        self.spawns[kind] += 1
        self.argv[kind] = argv
        if kind == "pr_list":
            if self.pr_list_missing:
                raise FileNotFoundError("gh")
            return _Proc(0, json.dumps(self.rows).encode(), b"", self.delay)
        if kind == "required":
            if self.required is None:
                return _Proc(1, b"", b"HTTP 403: Resource not accessible (x)\nmore", self.delay)
            return _Proc(0, json.dumps(self.required).encode(), b"", self.delay)
        if self.heads is None:
            return _Proc(1, b"", b"GraphQL: rate limited", self.delay)
        body = {"data": {"repository": {"pullRequests": {"nodes": self.nodes}}}}
        return _Proc(0, json.dumps(body).encode(), b"", self.delay)


@pytest.fixture(autouse=True)
def _fresh_caches():
    portal_routes._reset_cicd_cache()
    yield
    portal_routes._reset_cicd_cache()


def _payload(monkeypatch: pytest.MonkeyPatch, fake: _FakeGh) -> dict[str, Any]:
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    return asyncio.run(portal_routes._read_prs_payload())


def _by_number(payload: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {p["number"]: p for p in payload["prs"]}


# ── mergeable == CLEAN; drafts never mergeable, blocked or BREACH ──────────


class TestFleetMergeableAndVerdict:
    def test_seven_blocked_four_clean_four_conflicting_drafts_is_four_mergeable_no_breach(
        self, monkeypatch
    ):
        """THE red-first fixture (prs-02 + prs-V01, the 10-09 fleet's shape)."""
        missing_shards = [_check("lint"), _check("typecheck"), _check("test (non-domains, x)")]
        prs = (
            [_pr(2000 + i, merge_state="BLOCKED", checks=missing_shards) for i in range(7)]
            + [_pr(2487 + i) for i in range(4)]
            + [
                _pr(2100 + i, draft=True, mergeable="CONFLICTING", merge_state="DIRTY")
                for i in range(4)
            ]
        )
        s = _payload(monkeypatch, _FakeGh(prs))["summary"]
        assert s["open_count"] == 15
        assert s["mergeable_clean"] == 4  # gh `mergeable` said 11
        assert s["mergeable_blocked"] == 0  # every conflict is a draft
        assert s["blocked_by_protection"] == 7
        assert s["drafts_count"] == 4
        assert s["verdict"] == "FLEET CLEAR"

    def test_control_a_non_draft_conflict_raises_breach(self, monkeypatch):
        prs = [_pr(1), _pr(2, mergeable="CONFLICTING", merge_state="DIRTY")]
        s = _payload(monkeypatch, _FakeGh(prs))["summary"]
        assert s["mergeable_blocked"] == 1
        assert s["verdict"] == "BREACH"

    def test_control_a_non_draft_red_ci_raises_breach(self, monkeypatch):
        prs = [_pr(1), _pr(2, checks=[*_all_required_green(), _check("tz-utc", "FAILURE")])]
        s = _payload(monkeypatch, _FakeGh(prs))["summary"]
        assert s["ci_red"] == 1
        assert s["ci_red_ready"] == 1
        assert s["verdict"] == "BREACH"

    def test_a_draft_red_ci_is_counted_red_but_raises_no_breach(self, monkeypatch):
        prs = [_pr(1), _pr(2, draft=True, checks=[_check("lint", "FAILURE")])]
        s = _payload(monkeypatch, _FakeGh(prs))["summary"]
        assert s["ci_red"] == 1  # the CI tile still shows it red
        assert s["ci_red_ready"] == 0
        assert s["verdict"] == "FLEET CLEAR"

    @pytest.mark.parametrize(
        ("merge_state", "clean"),
        [("CLEAN", 1), ("BLOCKED", 0), ("BEHIND", 0), ("UNSTABLE", 0), ("HAS_HOOKS", 0),
         ("UNKNOWN", 0), ("DIRTY", 0)],
    )  # fmt: skip
    def test_mergeable_means_merge_state_clean_not_gh_mergeable(
        self, monkeypatch, merge_state, clean
    ):
        s = _payload(monkeypatch, _FakeGh([_pr(1, merge_state=merge_state)]))["summary"]
        assert s["mergeable_clean"] == clean

    def test_merge_state_unknown_is_counted_as_unknown_not_mergeable(self, monkeypatch):
        s = _payload(monkeypatch, _FakeGh([_pr(1, merge_state="UNKNOWN")]))["summary"]
        assert s["mergeable_clean"] == 0
        assert s["merge_state_unknown"] == 1

    def test_a_clean_draft_is_not_mergeable(self, monkeypatch):
        s = _payload(monkeypatch, _FakeGh([_pr(1, draft=True)]))["summary"]
        assert s["mergeable_clean"] == 0
        assert s["drafts_count"] == 1

    def test_a_blocked_draft_is_not_counted_blocked(self, monkeypatch):
        s = _payload(monkeypatch, _FakeGh([_pr(1, draft=True, merge_state="BLOCKED")]))["summary"]
        assert s["blocked_by_protection"] == 0

    def test_a_draft_is_counted_in_no_merge_or_breach_bucket(self, monkeypatch):
        drafts = [
            _pr(1, draft=True),
            _pr(2, draft=True, mergeable="CONFLICTING", merge_state="DIRTY"),
            _pr(3, draft=True, merge_state="BLOCKED"),
            _pr(4, draft=True, merge_state="UNKNOWN"),
            _pr(5, draft=True, checks=[_check("lint", "FAILURE")]),
        ]
        s = _payload(monkeypatch, _FakeGh(drafts))["summary"]
        assert s["drafts_count"] == 5
        for bucket in ("mergeable_clean", "mergeable_blocked", "blocked_by_protection",
                       "merge_state_unknown", "ci_red_ready"):  # fmt: skip
            assert s[bucket] == 0, bucket
        assert s["verdict"] == "FLEET CLEAR"

    def test_an_empty_fleet_reads_queue_empty(self, monkeypatch):
        s = _payload(monkeypatch, _FakeGh([]))["summary"]
        assert s["verdict"] == "QUEUE EMPTY"

    def test_gh_missing_reads_fetch_error_not_queue_empty(self, monkeypatch):
        p = _payload(monkeypatch, _FakeGh([_pr(1)], pr_list_missing=True))
        assert p["summary"]["verdict"] == "FETCH ERROR"
        assert "gh CLI not installed" in p["errors"]


# ── required checks from branch protection ──────────────────────────────


class TestRequiredChecks:
    def test_green_rollup_missing_a_required_check_is_not_green(self, monkeypatch):
        """prs-02: a ✓ on a PR that lacks a required check is a false ✓."""
        checks = [_check("lint"), _check("typecheck"), _check("workflow-lint")]
        p = _payload(monkeypatch, _FakeGh([_pr(1, merge_state="BLOCKED", checks=checks)]))
        s = p["summary"]
        assert s["ci_green"] == 0
        assert s["ci_incomplete"] == 1
        pr = p["prs"][0]
        assert pr["ci_rollup"] == "success"  # the raw rollup, unchanged
        assert pr["ci_status"] == "incomplete"
        assert pr["required_checks_unmet"] == ["test (non-domains-1, 1)"]

    def test_control_every_required_check_green_is_green(self, monkeypatch):
        p = _payload(monkeypatch, _FakeGh([_pr(1)]))
        assert p["summary"]["ci_green"] == 1
        assert p["prs"][0]["ci_status"] == "success"
        assert p["prs"][0]["required_checks_unmet"] == []
        assert p["required_checks"] == {"known": True, "contexts": sorted(REQUIRED), "error": None}

    def test_a_required_check_still_in_flight_is_pending_not_green(self, monkeypatch):
        checks = [
            _check("lint"),
            _check("typecheck"),
            _check("test (non-domains-1, 1)", "", "IN_PROGRESS"),
        ]
        p = _payload(monkeypatch, _FakeGh([_pr(1, checks=checks)]))
        assert p["summary"]["ci_green"] == 0
        assert p["prs"][0]["ci_status"] == "pending"
        assert p["prs"][0]["required_checks_unmet"] == ["test (non-domains-1, 1)"]

    def test_a_required_check_skipped_or_neutral_counts_as_passing(self, monkeypatch):
        checks = [
            _check("lint", "SKIPPED"),
            _check("typecheck", "NEUTRAL"),
            _check("test (non-domains-1, 1)"),
        ]
        p = _payload(monkeypatch, _FakeGh([_pr(1, checks=checks)]))
        assert p["prs"][0]["ci_status"] == "success"

    def test_a_required_check_with_one_run_still_in_flight_is_unmet(self, monkeypatch):
        """Every run of a required check must pass: one green run beside a re-run still
        in flight is not a met check."""
        checks = [*_all_required_green(), _check("lint", "", "IN_PROGRESS")]
        p = _payload(monkeypatch, _FakeGh([_pr(1, checks=checks)]))
        assert p["prs"][0]["required_checks_unmet"] == ["lint"]
        assert p["prs"][0]["ci_status"] == "pending"

    def test_required_checks_unreadable_says_unknown_and_never_green(self, monkeypatch):
        p = _payload(monkeypatch, _FakeGh.required_fails([_pr(1)]))
        s = p["summary"]
        assert s["ci_green"] == 0
        assert s["ci_unverified"] == 1
        assert p["prs"][0]["ci_status"] == "unverified"
        assert p["prs"][0]["required_checks_unmet"] is None
        rc = p["required_checks"]
        assert rc["known"] is False
        assert rc["contexts"] == []
        assert (
            rc["error"]
            == "gh api required_status_checks: rc=1: HTTP 403: Resource not accessible (x)"
        )
        assert rc["error"] in p["errors"]

    def test_required_set_is_the_union_of_checks_and_contexts(self, monkeypatch):
        required = {"contexts": ["lint"], "checks": [{"context": "typecheck", "app_id": 1}]}
        fake = _FakeGh([_pr(1, checks=[_check("lint")]), _pr(2, checks=[_check("typecheck")])],
                       required=required)  # fmt: skip
        p = _payload(monkeypatch, fake)
        assert p["required_checks"]["contexts"] == ["lint", "typecheck"]
        by = _by_number(p)
        assert by[1]["required_checks_unmet"] == ["typecheck"]
        assert by[2]["required_checks_unmet"] == ["lint"]

    def test_a_status_context_satisfies_a_required_check_by_its_context(self, monkeypatch):
        checks = [{"__typename": "StatusContext", "context": "lint", "state": "SUCCESS"}]
        p = _payload(monkeypatch, _FakeGh([_pr(1, checks=checks)], required={"contexts": ["lint"]}))
        assert p["prs"][0]["ci_status"] == "success"

    def test_a_required_body_without_either_list_is_unknown(self, monkeypatch):
        p = _payload(monkeypatch, _FakeGh([_pr(1)], required={"url": "x"}))
        assert p["required_checks"]["known"] is False
        assert p["prs"][0]["ci_status"] == "unverified"

    def test_required_checks_are_cached_long_and_a_failed_read_is_not_cached(self, monkeypatch):
        ok = _FakeGh([_pr(1)])
        _payload(monkeypatch, ok)
        portal_routes._PRS_CACHE.clear()
        _payload(monkeypatch, ok)
        assert ok.spawns["pr_list"] == 2
        assert ok.spawns["required"] == 1  # the long-TTL cache answered the second fetch

        portal_routes._reset_cicd_cache()
        bad = _FakeGh.required_fails([_pr(1)])
        _payload(monkeypatch, bad)
        portal_routes._PRS_CACHE.clear()
        _payload(monkeypatch, bad)
        assert bad.spawns["required"] == 2  # a failure retries on the next cold fetch


# ── staleness keys on the head commit, not updatedAt ─────────────────────


class TestStaleness:
    def test_a_bulk_touched_updated_at_with_an_old_head_commit_is_still_stale(self, monkeypatch):
        """prs-03: a 14-second metadata touch reset updatedAt on 12 PRs 19-38 days old."""
        pr = _pr(1, created=NOW - timedelta(days=30), updated=NOW - timedelta(minutes=5),
                 head=NOW - timedelta(days=20))  # fmt: skip
        p = _payload(monkeypatch, _FakeGh([pr]))
        assert p["prs"][0]["is_stale"] is True
        assert p["summary"]["stale_count"] == 1
        assert p["prs"][0]["head_committed_at"] == _iso(NOW - timedelta(days=20))
        assert p["prs"][0]["last_activity_at"] == _iso(NOW - timedelta(days=20))

    def test_control_a_fresh_head_commit_is_not_stale(self, monkeypatch):
        pr = _pr(1, created=NOW - timedelta(days=30), updated=NOW - timedelta(days=30),
                 head=NOW - timedelta(hours=2))  # fmt: skip
        p = _payload(monkeypatch, _FakeGh([pr]))
        assert p["prs"][0]["is_stale"] is False
        assert p["summary"]["stale_count"] == 0

    def test_a_pr_opened_today_on_old_commits_is_not_stale(self, monkeypatch):
        pr = _pr(1, created=NOW - timedelta(hours=3), head=NOW - timedelta(days=10))
        p = _payload(monkeypatch, _FakeGh([pr]))
        assert p["prs"][0]["is_stale"] is False
        assert p["prs"][0]["last_activity_at"] == _iso(NOW - timedelta(hours=3))

    def test_the_stale_bound_is_three_days(self, monkeypatch):
        # The clock is pinned to NOW: a ±10 min margin off an import-time NOW broke when
        # a 42-minute full-suite run reached this test long after collection.
        old = NOW - timedelta(days=30)
        prs = [
            _pr(1, created=old, head=NOW - timedelta(days=3, minutes=-10)),
            _pr(2, created=old, head=NOW - timedelta(days=3, minutes=10)),
        ]
        monkeypatch.setattr("time.time", lambda: NOW.timestamp())
        by = _by_number(_payload(monkeypatch, _FakeGh(prs)))
        assert by[1]["is_stale"] is False
        assert by[2]["is_stale"] is True

    def test_exactly_three_days_is_not_yet_stale(self, monkeypatch):
        """The bound at the exact instant: stale means OLDER than 3 days."""
        now = 1_800_000_000
        at = datetime.fromtimestamp(now - 3 * 86400, UTC)
        old = datetime.fromtimestamp(now - 30 * 86400, UTC)
        prs = [_pr(1, created=old, head=at), _pr(2, created=old, head=at - timedelta(seconds=1))]
        monkeypatch.setattr("time.time", lambda: float(now))
        by = _by_number(_payload(monkeypatch, _FakeGh(prs)))
        assert by[1]["is_stale"] is False
        assert by[2]["is_stale"] is True

    def test_the_head_query_asks_for_the_last_commit_of_open_prs(self, monkeypatch):
        """``commits(last: 1)`` is the head; the fake cannot model GraphQL, so pin the
        query (verified against the live API on 10-09: 17 of 17 oids were the head)."""
        fake = _FakeGh([_pr(1)])
        _payload(monkeypatch, fake)
        argv = fake.argv["head_dates"]
        (query,) = [a for a in argv if a.startswith("query=")]
        assert "pullRequests(states:OPEN,first:100)" in query
        assert "commits(last:1){nodes{commit{committedDate}}}" in query
        assert "owner=sibyl-o" in argv and "name=sibyl" in argv
        assert fake.argv["required"][2] == (
            "repos/sibyl-o/sibyl/branches/main/protection/required_status_checks"
        )

    def test_head_dates_unreadable_reports_staleness_unknown_not_fresh(self, monkeypatch):
        pr = _pr(1, created=NOW - timedelta(days=30), updated=NOW - timedelta(minutes=5),
                 head=NOW - timedelta(days=20))  # fmt: skip
        p = _payload(monkeypatch, _FakeGh([pr], heads=None))
        assert p["head_dates_known"] is False
        assert p["summary"]["stale_count"] is None
        assert p["prs"][0]["is_stale"] is None
        assert p["prs"][0]["last_activity_at"] is None
        assert any(e.startswith("gh api graphql (head commits): rc=1") for e in p["errors"])

    def test_a_pr_missing_from_the_head_query_falls_back_to_its_creation(self, monkeypatch):
        row, _node = _pr(1, created=NOW - timedelta(days=9), updated=NOW - timedelta(minutes=5))
        fake = _FakeGh([])
        fake.rows = [row]  # gh pr list sees it; the head query (run concurrently) does not
        p = _payload(monkeypatch, fake)
        assert p["head_dates_known"] is True
        assert p["prs"][0]["head_committed_at"] is None
        assert p["prs"][0]["is_stale"] is True


# ── single-flight cache ───────────────────────────────────────────────


class TestSingleFlight:
    def test_concurrent_cold_requests_share_one_gh_pr_list_spawn(self, monkeypatch):
        """prs-01: a plain TTL cache let N concurrent cold requests each shell out."""
        fake = _FakeGh([_pr(1), _pr(2)], delay=0.05)
        monkeypatch.setattr("asyncio.create_subprocess_exec", fake)

        async def burst() -> list[dict[str, Any]]:
            return await asyncio.gather(*(portal_routes._read_prs_payload() for _ in range(8)))

        results = asyncio.run(burst())
        assert fake.spawns["pr_list"] == 1
        assert fake.spawns["head_dates"] == 1
        assert fake.spawns["required"] == 1
        assert all(r is results[0] for r in results)
        assert results[0]["summary"]["open_count"] == 2

    def test_a_warm_cache_spawns_nothing_and_a_cleared_one_refetches_once(self, monkeypatch):
        fake = _FakeGh([_pr(1)])
        first = _payload(monkeypatch, fake)
        assert _payload(monkeypatch, fake) is first
        assert fake.spawns["pr_list"] == 1
        portal_routes._PRS_CACHE.clear()
        _payload(monkeypatch, fake)
        assert fake.spawns["pr_list"] == 2

    def test_a_gh_failure_payload_is_cached_for_the_ttl_like_before(self, monkeypatch):
        fake = _FakeGh([_pr(1)], pr_list_missing=True)
        _payload(monkeypatch, fake)
        _payload(monkeypatch, fake)
        assert fake.spawns["pr_list"] == 1


# ── prs.html static checks (no JS runs in CI) ───────────────────────────


def _js_block(src: str, opener: str) -> str:
    """The brace-balanced body that follows ``opener`` (first ``{`` after it)."""
    start = src.index(opener)
    i = src.index("{", start)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[i : j + 1]
    raise AssertionError(f"unbalanced block after {opener!r}")


@pytest.fixture(scope="module")
def page() -> str:
    return PRS_HTML.read_text()


class TestPrsPageStatic:
    def test_hero_verdict_is_the_servers_verdict(self, page):
        """prs-V01: the client renders summary.verdict; it never re-derives BREACH."""
        body = _js_block(page, "function bootHero(")
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        # FETCH ERROR is also painted for a network failure (fetchErr), so it is checked
        # by presence below rather than by a unique assignment.
        for verdict in ("QUEUE EMPTY", "BREACH", "FLEET CLEAR"):
            sets = [i for i, ln in enumerate(lines) if ln == f'state = "{verdict}";']
            assert len(sets) == 1, (verdict, sets)
            guard = lines[sets[0] - 1]
            assert guard == f'}} else if (s.verdict === "{verdict}") {{', guard
        assert 'else if (s.verdict === "FETCH ERROR")' in body
        assert not re.search(r"\bci_red\b", body)  # bare ci_red counts drafts
        breach = _js_block(body, 'else if (s.verdict === "BREACH")')
        assert "s.ci_red_ready" in breach
        assert body.count("mergeable_blocked") == breach.count("mergeable_blocked") > 0

    def test_hero_mergeable_number_and_label_come_from_the_clean_count(self, page):
        body = _js_block(page, "function bootHero(")
        assert 'bigText = (s.mergeable_clean || 0) + " / " + (s.open_count || 0);' in body
        assert 'lblText = "mergeable · open";' in body
        assert "const readyCount = s.mergeable_clean || 0;" in body
        assert "MERGEABLE" not in body  # no client-side count from gh `mergeable`

    def test_tiles_and_table_paint_a_loading_placeholder_before_the_fetch(self, page):
        boot = _js_block(page, "App.pages.prs = async function")
        before = boot[: boot.index("await loadAndRender()")]
        for call in ("bootHero(null);", "bootTiles(null);", "bootTable(null);"):
            assert call in before, call
        render = _js_block(page, "async function loadAndRender(")
        assert "bootTiles(payload, fetchErr);" in render
        assert "bootTable(payload, fetchErr);" in render
        for fn in ("function bootTiles(", "function bootTable("):
            body = _js_block(page, fn)
            loading = _js_block(body, "if (!p && !fetchErr)")
            assert "skeleton" in loading, fn

    def test_ci_glyph_and_tile_never_show_green_for_incomplete_or_unverified(self, page):
        glyphs = _js_block(page, "const CI_GLYPH =")
        for key in ("incomplete", "unverified"):
            entry = re.search(rf"^\s*{key}:\s*\{{([^}}]*)\}}", glyphs, re.M)
            assert entry, key
            assert "✓" not in entry.group(1) and '"pos"' not in entry.group(1), key
        assert "CI_GLYPH[r.ci_status]" in page
        tiles = _js_block(page, "function bootTiles(")
        assert re.search(r"const ciTotal = [^;]*s\.ci_incomplete[^;]*s\.ci_unverified", tiles)
        assert "required checks unknown" in tiles

    def test_activity_column_and_stale_tile_key_on_last_activity(self, page):
        """prs-03: the Updated column showed updatedAt beside an is_stale on a different clock."""
        assert "relTime(r.updatedAt)" not in page
        assert "relTime(r.last_activity_at)" in page
        tiles = _js_block(page, "function bootTiles(")
        assert "s.stale_count == null" in tiles
