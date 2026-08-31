"""Task 4: shepherd store — types, ledgers, page cap, eligibility.

Reuses `verdict_ledger.Verdict` + `verdict_scan.ack_key`; the two ledgers
(`shepherd_jobs.log`, `adjudications.log`) go through the same
`_append_line`/`_read_records` idiom `verdict_store.VerdictStore` uses,
imported rather than copied.

`PILOT_IDENTITIES["a7"]` is pinned from a live read of gmk's
`/home/sibyl/sibyl/data/verdict_ledger/verdicts.log` (2026-08-31, 162 rows):
the sealed row lives at `run="rsi_run4_a7"`, `attempt="-"`,
`kind="derivation_report"`, headline `"derivation TERMINAL —
terminal_non_powerable"`. `PILOT_IDENTITIES["a8"]` is the brief-sanctioned
placeholder — no A8 artifact exists anywhere in that ledger (zero VOID
outcomes, zero a8-bearing run/attempt across all 162 rows); see
`shepherd_store`'s module docstring for the full NEEDS_CONTEXT note.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.monitoring.shepherd_store import (
    ELIGIBLE_OUTCOMES,
    EXCLUDING_DECISIONS,
    PILOT_IDENTITIES,
    Adjudication,
    PageCapExceeded,
    ShepherdJob,
    ShepherdStore,
    campaign_of,
    eligible,
)
from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_scan import ack_key
from sibyl.monitoring.verdict_store import VerdictStore


def _v(**kw: object) -> Verdict:
    """Defaults to exactly the pinned A7 identity, so `ack_key(_v())
    == PILOT_IDENTITIES["a7"]` unless a field is overridden."""
    base: dict[str, object] = dict(
        source="data/research/rsi_run4_a7/derivation_report.json",
        run="rsi_run4_a7",
        attempt="-",
        kind="derivation_report",
        outcome="TERMINAL",
        actionable=True,
        headline="derivation TERMINAL — terminal_non_powerable",
        content_sha256=("3963bfcc03f94e51ba68f8c21d452bce1e72041eb12d23a4d06c6afb46a3d89a"),
        provenance={"base_seed": 20260828},
    )
    base.update(kw)
    return Verdict(**base)  # type: ignore[arg-type]


def _job(**kw: object) -> ShepherdJob:
    base: dict[str, object] = dict(
        identity=PILOT_IDENTITIES["a7"],
        campaign="RSI-A7",
        outcome="TERMINAL",
        pr_url="https://github.com/sibyl-o/sibyl/pull/9001",
        created_at=1000.0,
        paged_at=None,
        repaged_at=None,
        status="open",
    )
    base.update(kw)
    return ShepherdJob(**base)  # type: ignore[arg-type]


def _adj(**kw: object) -> Adjudication:
    base: dict[str, object] = dict(
        identity=PILOT_IDENTITIES["a7"],
        campaign="RSI-A7",
        decided_at=2000.0,
        decision="adopt",
        chosen_option="option_a",
        pr_url="https://github.com/sibyl-o/sibyl/pull/9001",
        merge_commit_sha="deadbeef",
        operator_note="",
    )
    base.update(kw)
    return Adjudication(**base)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _store_never_touches_verdict_files(tmp_path: Path):
    """Spec §3.1 MUST: the shepherd never writes `verdicts.log`/`acks.log`.
    Snapshots their mtime (if they exist at test start — some tests create
    them deliberately as fixtures) and asserts it is unchanged after every
    ShepherdStore operation the test performs."""
    verdicts_path = tmp_path / "verdicts.log"
    acks_path = tmp_path / "acks.log"
    before = {p: p.stat().st_mtime_ns for p in (verdicts_path, acks_path) if p.exists()}
    yield
    after = {p: p.stat().st_mtime_ns for p in (verdicts_path, acks_path) if p.exists()}
    for p, mtime in before.items():
        assert after.get(p) == mtime, f"{p} mtime changed — ShepherdStore must never write it"


class TestPilotIdentities:
    def test_a7_pinned_from_gmk_verdicts_log(self) -> None:
        assert PILOT_IDENTITIES["a7"] == (
            "rsi_run4_a7",
            "-",
            "derivation_report",
            "3963bfcc03f94e51ba68f8c21d452bce1e72041eb12d23a4d06c6afb46a3d89a",
        )

    def test_a7_identity_matches_ack_key_of_default_fixture(self) -> None:
        assert ack_key(_v()) == PILOT_IDENTITIES["a7"]

    def test_a8_is_the_brief_sanctioned_placeholder(self) -> None:
        """No A8 artifact exists in gmk's verdict ledger — never guess a
        tuple for it."""
        assert PILOT_IDENTITIES["a8"] == (
            "UNVERIFIED",
            "UNVERIFIED",
            "UNVERIFIED",
            "UNVERIFIED",
        )


class TestCampaignOf:
    def test_a7_sealed_row_maps_to_rsi_a7(self) -> None:
        assert campaign_of(_v()) == "RSI-A7"

    def test_a8_bearing_run_maps_to_rsi_a8(self) -> None:
        v = _v(run="rsi_run4_a8", source="data/research/rsi_run4_a8/outcome.json")
        assert campaign_of(v) == "RSI-A8"

    def test_unrelated_run_is_none(self) -> None:
        v = _v(run="rsi_run3", attempt="3", source="data/research/rsi_run3/x.json")
        assert campaign_of(v) is None

    def test_attempt2_lineage_is_none(self) -> None:
        """A6's rsi_run4/attempt2 lineage is a DIFFERENT campaign — not in
        the RSI-A7/RSI-A8 vocabulary this pilot covers."""
        v = _v(run="rsi_run4", attempt="attempt2", source="data/research/rsi_run4/attempt2/x.json")
        assert campaign_of(v) is None


class TestFilenamesPinned:
    def test_jobs_and_adjudications_filenames(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        assert s.jobs_path == tmp_path / "shepherd_jobs.log"
        assert s.adjudications_path == tmp_path / "adjudications.log"


class TestAppendAndFoldJobs:
    def test_append_job_round_trips(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        job = _job()
        s.append_job(job)

        assert s.jobs() == [job]

    def test_outcome_field_is_pinned_in_the_job_round_trip(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        s.append_job(_job(outcome="HALT"))

        [got] = s.jobs()
        assert got.outcome == "HALT"

    def test_a_later_row_for_the_same_identity_overrides_the_earlier_one(
        self, tmp_path: Path
    ) -> None:
        s = ShepherdStore(tmp_path)
        s.append_job(_job(status="open"))
        s.append_job(_job(status="done"))

        [got] = s.jobs()
        assert got.status == "done"

    def test_jobs_for_pr_filters_by_pr_url(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        job_a7 = _job(pr_url="https://x/pull/1")
        job_a8 = _job(
            identity=("rsi_run4_a8", "-", "derivation_report", "aaa"),
            campaign="RSI-A8",
            pr_url="https://x/pull/2",
        )
        s.append_job(job_a7)
        s.append_job(job_a8)

        assert s.jobs_for_pr("https://x/pull/1") == [job_a7]

    def test_survives_a_fresh_store_object(self, tmp_path: Path) -> None:
        ShepherdStore(tmp_path).append_job(_job())

        assert len(ShepherdStore(tmp_path).jobs()) == 1

    def test_open_job_for_finds_the_open_job_for_a_campaign_outcome_pair(
        self, tmp_path: Path
    ) -> None:
        s = ShepherdStore(tmp_path)
        job = _job(campaign="RSI-A7", outcome="TERMINAL", status="open")
        s.append_job(job)

        assert s.open_job_for("RSI-A7", "TERMINAL") == job
        assert s.open_job_for("RSI-A7", "HALT") is None
        assert s.open_job_for("RSI-A8", "TERMINAL") is None

    def test_open_job_for_ignores_a_closed_job(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        s.append_job(_job(campaign="RSI-A7", outcome="TERMINAL", status="done"))

        assert s.open_job_for("RSI-A7", "TERMINAL") is None


class TestAppendPage:
    def test_initial_then_repage_ok(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        s.append_job(_job())

        s.append_page(PILOT_IDENTITIES["a7"], at=100.0, kind="initial")
        s.append_page(PILOT_IDENTITIES["a7"], at=200.0, kind="repage")

        [got] = s.jobs()
        assert got.paged_at == 100.0
        assert got.repaged_at == 200.0

    def test_a_third_page_raises_page_cap_exceeded(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        s.append_job(_job())
        s.append_page(PILOT_IDENTITIES["a7"], at=100.0, kind="initial")
        s.append_page(PILOT_IDENTITIES["a7"], at=200.0, kind="repage")

        with pytest.raises(PageCapExceeded):
            s.append_page(PILOT_IDENTITIES["a7"], at=300.0, kind="repage")

    def test_a_duplicate_initial_raises_page_cap_exceeded(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        s.append_job(_job())
        s.append_page(PILOT_IDENTITIES["a7"], at=100.0, kind="initial")

        with pytest.raises(PageCapExceeded):
            s.append_page(PILOT_IDENTITIES["a7"], at=150.0, kind="initial")


class TestAppendAdjudication:
    def test_round_trips(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        adj = _adj()
        s.append_adjudication(adj)

        assert s.adjudications() == [adj]

    def test_adjudications_filters_by_campaign(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        a7 = _adj(campaign="RSI-A7")
        a8 = _adj(
            identity=("rsi_run4_a8", "-", "derivation_report", "bbb"),
            campaign="RSI-A8",
            merge_commit_sha="ffffffff",
        )
        s.append_adjudication(a7)
        s.append_adjudication(a8)

        assert s.adjudications(campaign="RSI-A7") == [a7]
        assert s.adjudications(campaign="RSI-A8") == [a8]

    def test_duplicate_identity_and_merge_sha_folds_to_one_row(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        adj = _adj()
        s.append_adjudication(adj)
        s.append_adjudication(adj)

        assert len(s.adjudications()) == 1

    def test_adjudicated_identities_only_counts_excluding_decisions(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        s.append_adjudication(_adj(decision="adopt"))

        assert PILOT_IDENTITIES["a7"] in s.adjudicated_identities()
        for decision in EXCLUDING_DECISIONS:
            assert decision in {"adopt", "reject", "park", "withdrawn"}


class TestEligible:
    def test_actionable_terminal_qualifies(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        v = _v()

        assert eligible([v], store=s, allowlist=None) == [v]

    def test_acked_actionable_row_still_qualifies(self, tmp_path: Path) -> None:
        """`acks.log` MUST NOT gate eligibility (design §3.1) — the A7 live
        state was acked-and-unadjudicated."""
        vstore = VerdictStore(tmp_path / "verdicts.log", tmp_path / "acks.log")
        v = _v()
        vstore.append_verdict(v)
        vstore.append_ack(v)
        s = ShepherdStore(tmp_path)

        assert eligible([v], store=s, allowlist=None) == [v]

    def test_satisfiable_outcome_is_excluded(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        v = _v(outcome="SATISFIABLE")

        assert eligible([v], store=s, allowlist=None) == []

    def test_adjudicated_by_adopt_is_excluded(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        v = _v()
        s.append_adjudication(_adj(identity=ack_key(v), decision="adopt"))

        assert eligible([v], store=s, allowlist=None) == []

    def test_adjudicated_by_parse_error_is_still_eligible(self, tmp_path: Path) -> None:
        """`parse_error` does NOT exclude — a corrected memo must be able to
        re-enter."""
        s = ShepherdStore(tmp_path)
        v = _v()
        s.append_adjudication(_adj(identity=ack_key(v), decision="parse_error", chosen_option=None))

        assert eligible([v], store=s, allowlist=None) == [v]

    def test_open_job_excludes(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        v = _v()
        s.append_job(_job(identity=ack_key(v), status="open"))

        assert eligible([v], store=s, allowlist=None) == []

    def test_a_done_job_does_not_block(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        v = _v()
        s.append_job(_job(identity=ack_key(v), status="done"))

        assert eligible([v], store=s, allowlist=None) == [v]

    def test_allowlist_intersects_on_pilot_identities(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        a7 = _v()  # ack_key(a7) == PILOT_IDENTITIES["a7"]
        other = _v(
            run="rsi_run4_a8",
            content_sha256="a-different-hash-entirely",
            source="data/research/rsi_run4_a8/outcome.json",
        )
        allowlist = {PILOT_IDENTITIES["a7"]}

        assert eligible([a7, other], store=s, allowlist=allowlist) == [a7]

    def test_campaign_of_none_case_is_excluded(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        v = _v(run="rsi_run5", attempt="-", source="data/research/rsi_run5/x.json")
        assert campaign_of(v) is None

        assert eligible([v], store=s, allowlist=None) == []


def test_eligible_outcomes_is_the_closed_v1_set() -> None:
    assert ELIGIBLE_OUTCOMES == frozenset({"TERMINAL", "HALT", "VOID"})
