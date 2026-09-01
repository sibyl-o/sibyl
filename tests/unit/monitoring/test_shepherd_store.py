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
    CONFLICT_IGNORED,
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
from sibyl.monitoring.verdict_store import LedgerCorruption, VerdictStore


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


def _sentinel_verdict() -> Verdict:
    """A distinct, real, round-trippable `Verdict` — never the `_v()` default
    identity used everywhere else — seeded into the store-discipline
    fixture's `verdicts.log`/`acks.log` below."""
    return Verdict(
        source="data/research/_fixture_sentinel/outcome.json",
        run="_fixture_sentinel",
        attempt="-",
        kind="outcome",
        outcome="VIABLE",
        actionable=False,
        headline="fixture sentinel row — proves ShepherdStore never touches this file",
        content_sha256="sentinel00000000000000000000000000000000000000000000000000000",
        provenance={},
    )


@pytest.fixture(autouse=True)
def _store_never_touches_verdict_files(tmp_path: Path):
    """Spec §3.1 MUST: `ShepherdStore` never opens, reads, or writes
    `verdicts.log`/`acks.log` — those are the collector's own outbox.

    Fix round 1 / finding 1: `tmp_path` is fresh per test, so an
    existence-gated "if it exists, remember its mtime" snapshot is always
    `{}` at fixture setup and the post-test loop never runs — vacuous. Proven
    vacuous by a controller-directed mutation: injecting a stray
    `_append_line(store.store_dir / "acks.log", ...)` into `eligible()`
    still passed the full 32-test suite (see task-4-report.md "Fix round 1").

    Fixed by seeding BOTH files unconditionally with a real
    `VerdictStore.append_verdict`/`append_ack` round trip (not placeholder
    bytes) before `yield`, then asserting both mtime AND byte content are
    unchanged after. One test (`test_acked_actionable_row_still_qualifies`)
    legitimately needs its OWN verdict/ack pair as fixture setup for a
    different `VerdictStore`; it uses a separate `tmp_path/collector/`
    subdirectory so that setup never touches the two sentinel files this
    fixture is watching — `eligible()` takes a `ShepherdStore` and a raw
    verdict list, never a verdicts/acks path, so the physical location of
    that second store is immaterial to what the test verifies.
    """
    verdicts_path = tmp_path / "verdicts.log"
    acks_path = tmp_path / "acks.log"
    seed = _sentinel_verdict()
    VerdictStore(verdicts_path, acks_path).append_verdict(seed)
    VerdictStore(verdicts_path, acks_path).append_ack(seed)

    before_mtime = {p: p.stat().st_mtime_ns for p in (verdicts_path, acks_path)}
    before_bytes = {p: p.read_bytes() for p in (verdicts_path, acks_path)}

    yield

    for p in (verdicts_path, acks_path):
        assert p.stat().st_mtime_ns == before_mtime[p], (
            f"{p} mtime changed — ShepherdStore must never touch this file"
        )
        assert p.read_bytes() == before_bytes[p], (
            f"{p} content changed — ShepherdStore must never touch this file"
        )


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

    def test_beta7_suffix_is_not_a7(self) -> None:
        """Ruling 7 (Task 4 fix round 1): a BARE substring match on "a7"
        also matched "rsi_run4_beta7" — wrong. "a7" must be its own
        delimiter-bounded token."""
        v = _v(
            run="rsi_run4_beta7",
            attempt="-",
            source="data/research/rsi_run4_beta7/outcome.json",
        )
        assert campaign_of(v) is None

    def test_delta8_suffix_is_not_a8(self) -> None:
        """Same class as `test_beta7_suffix_is_not_a7`, for "a8"."""
        v = _v(
            run="rsi_run4_delta8",
            attempt="-",
            source="data/research/rsi_run4_delta8/outcome.json",
        )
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

    def test_a_committed_mid_file_corruption_in_jobs_log_raises_not_silently_drops(
        self, tmp_path: Path
    ) -> None:
        """Ruling 8 (Task 4 fix round 1): `jobs()` reads `strict=True` — the
        OPPOSITE of `VerdictStore.read_acks()`'s drop-tolerance. A silently
        dropped "open" row here would let `eligible()` re-fire on an
        identity that already has a live PR and open a duplicate one; a lost
        ack merely causes a duplicate SEND, the safe direction. This
        corrupts the FIRST (non-tail) record — a committed row that is now
        unreadable, never our own crash mid-write (a torn TAIL line is still
        tolerated either way, per `verdict_store._read_records`)."""
        s = ShepherdStore(tmp_path)
        s.append_job(_job(status="open"))
        s.append_job(_job(status="done"))

        raw = s.jobs_path.read_text()
        non_blank = [ln for ln in raw.split("\n") if ln.strip()]
        assert len(non_blank) == 2, "test assumption: two committed records"
        corrupted_first = non_blank[0][:-1] + "BROKEN}"  # syntactically invalid JSON
        s.jobs_path.write_text(raw.replace(non_blank[0], corrupted_first, 1))

        with pytest.raises(LedgerCorruption):
            s.jobs()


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

    def test_append_page_without_a_prior_job_raises_value_error(self, tmp_path: Path) -> None:
        """shepherd_store.py's `append_page`: a page must always follow
        `append_job` — there is nothing to update."""
        s = ShepherdStore(tmp_path)

        with pytest.raises(ValueError):
            s.append_page(PILOT_IDENTITIES["a7"], at=100.0, kind="initial")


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

    def test_a_second_terminal_decision_for_the_same_identity_raises(self, tmp_path: Path) -> None:
        """Ruling 14 (task-9 fix round 1): unreachable from the shepherd's
        own poller (which checks `adjudicated_identities()` itself before
        ever calling this), but any OTHER writer that tries to record a
        SECOND terminal decision for an already-adjudicated identity — via
        a different `merge_commit_sha`, so the plain dedup key doesn't
        already no-op it — must fail loud, not silently let fold-latest-
        wins reverse the first decision."""
        s = ShepherdStore(tmp_path)
        s.append_adjudication(_adj(decision="adopt", merge_commit_sha="first-sha"))

        with pytest.raises(ValueError):
            s.append_adjudication(_adj(decision="reject", merge_commit_sha="second-sha"))

        # the original decision is still the only one on record
        assert [a.decision for a in s.adjudications()] == ["adopt"]

    def test_a_second_parse_error_for_an_already_adjudicated_identity_does_not_raise(
        self, tmp_path: Path
    ) -> None:
        """`parse_error` is not terminal (`EXCLUDING_DECISIONS` excludes
        it) — the one-terminal-decision-per-identity guard must never block
        it, only a second row that is ITSELF terminal."""
        s = ShepherdStore(tmp_path)
        s.append_adjudication(_adj(decision="adopt", merge_commit_sha="first-sha"))

        s.append_adjudication(
            _adj(decision="parse_error", chosen_option=None, merge_commit_sha="second-sha")
        )

        assert {a.decision for a in s.adjudications()} == {"adopt", "parse_error"}

    def test_a_second_terminal_decision_for_a_different_identity_does_not_raise(
        self, tmp_path: Path
    ) -> None:
        s = ShepherdStore(tmp_path)
        s.append_adjudication(_adj(decision="adopt", merge_commit_sha="first-sha"))

        s.append_adjudication(
            _adj(
                identity=("rsi_run4_a8", "-", "derivation_report", "bbb"),
                campaign="RSI-A8",
                decision="reject",
                chosen_option=None,
                merge_commit_sha="unrelated-sha",
            )
        )

        assert {a.decision for a in s.adjudications()} == {"adopt", "reject"}


class TestEligible:
    def test_actionable_terminal_qualifies(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        v = _v()

        assert eligible([v], store=s, allowlist=None) == [v]

    def test_acked_actionable_row_still_qualifies(self, tmp_path: Path) -> None:
        """`acks.log` MUST NOT gate eligibility (design §3.1) — the A7 live
        state was acked-and-unadjudicated. Uses its OWN `collector/`
        subdirectory for this verdict/ack pair — see the store-discipline
        fixture's docstring for why a separate directory, not
        `tmp_path` itself, is used here."""
        collector_dir = tmp_path / "collector"
        vstore = VerdictStore(collector_dir / "verdicts.log", collector_dir / "acks.log")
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


class TestEligibleDedupesIdenticalIdentities:
    """Panel F8, CN-16. `verdicts.log` is append-only and CAN repeat a row —
    the collector's own `conflict` path re-appends one. Two rows folding to
    ONE `ack_key` yielded two candidates, and `_tick_locked` processes
    candidates in order: the first drafts and appends the job, the second then
    FINDS that job via `open_job_for` and `refresh_pr`s it, posting "another
    verdict landed for this open question" about the identity that just opened
    it — and inflating `eligible`/`refreshed` while it does."""

    def test_a_repeated_ledger_row_yields_one_candidate(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        v = _v()

        got = eligible([v, v], store=s, allowlist=None)

        assert got == [v]

    def test_two_rows_with_the_same_identity_but_different_prose_still_dedupe(
        self, tmp_path: Path
    ) -> None:
        """`ack_key` is lineage PLUS content, so a re-appended row differing
        only in a non-identity field is the SAME question."""
        s = ShepherdStore(tmp_path)
        first = _v(headline="first phrasing")
        second = _v(headline="a re-emitted phrasing")
        assert ack_key(first) == ack_key(second)

        got = eligible([first, second], store=s, allowlist=None)

        assert got == [first], "first-wins, matching the ledger's posture everywhere else"

    def test_distinct_identities_are_all_kept(self, tmp_path: Path) -> None:
        s = ShepherdStore(tmp_path)
        a = _v()
        b = _v(content_sha256="d" * 64)
        assert ack_key(a) != ack_key(b)

        assert eligible([a, b], store=s, allowlist=None) == [a, b]


def test_conflict_ignored_is_not_a_terminal_decision() -> None:
    """Panel F8, CN-3: the conflict row records a DROPPED answer, never a
    decision — so it must never close an identity's loop."""
    assert CONFLICT_IGNORED not in EXCLUDING_DECISIONS


def test_eligible_outcomes_is_the_closed_v1_set() -> None:
    assert ELIGIBLE_OUTCOMES == frozenset({"TERMINAL", "HALT", "VOID"})
