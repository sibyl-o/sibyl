"""scripts/check_determination_agreement.py — ADR-031 §1.1.

The acceptance criterion for this check is not that it runs. It is that it is
CAPABLE OF DISAGREEING: a parser/venue divergence must produce a FAIL rather than
passing silently. ``TestItCanActuallyFail`` drives the REAL weather settler over
the REAL venue determinations captured from Kalshi on 2026-09-17 and requires the
check to go red.

The rest of the file holds the properties ADR-031 says a check of this shape must
have, each written so that removing the property turns the test red:

* a settled row with no usable determination is a FAILURE, not an excluded row
  (kills "make the comparison an inner join" and "make a missing determination an
  excluded row")
* INSUFFICIENT is not PASS (kills "make INSUFFICIENT return pass")
* a one-armed sample is INSUFFICIENT however long it has been green (kills "drop
  the disagreement-region counter")
* quarantined rows are compared, never filtered (kills "let the check hide its own
  evidence")
"""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
_SCRIPT = REPO / "scripts" / "check_determination_agreement.py"
_FIXTURE = REPO / "tests" / "unit" / "reality" / "fixtures" / "kxhighchi_26sep16.json"

NOW = datetime(2026, 9, 17, 18, 0, tzinfo=UTC)
FRESH = NOW - timedelta(hours=2)


def _mod():
    name = "check_determination_agreement"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # Registered BEFORE exec: `from __future__ import annotations` makes
    # @dataclass resolve its field types through sys.modules[cls.__module__].
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _row(contract_id, outcome, *, quarantined=False, prediction_id="p1", settle_reason="forecast"):
    # `settle_reason` defaults to "forecast" — a row that DERIVED its own outcome, which
    # is the only kind this check can say anything about. Pass "venue_determination" for
    # a row that inherited the venue's verdict instead; those are excluded, not compared.
    return {
        "prediction_id": prediction_id,
        "contract_id": contract_id,
        "model_id": "weather_v1",
        "model_version": 1,
        "outcome": outcome,
        "settled_at": NOW - timedelta(hours=1),
        "settle_reason": settle_reason,
        "quarantined": quarantined,
        "quarantine_reason": None,
    }


def _det(
    contract_id,
    venue_result="no",
    *,
    attachment="confirmed",
    fetch_error=None,
    venue_ticker=None,
    fetched_at=FRESH,
    determination_id=None,
    venue_status="finalized",
):
    return {
        "determination_id": determination_id or f"{contract_id}:{venue_result}:{fetched_at}",
        "requested_ticker": contract_id,
        "venue_ticker": contract_id if venue_ticker is None else venue_ticker,
        "venue_result": venue_result,
        "venue_status": venue_status,
        "attachment": attachment,
        "fetched_at": fetched_at,
        "http_status": 200,
        "fetch_error": fetch_error,
    }


def _evaluate(rows, dets, **kw):
    mod = _mod()
    return mod, mod.evaluate_agreement(rows, dets, domain="weather", now=NOW, **kw)


# ---------------------------------------------------------------------------
# The acceptance criterion: it must be able to FAIL on real data
# ---------------------------------------------------------------------------


@dataclass
class _Obs:
    """The synthetic observation the venue's own ladder implies.

    KXHIGHCHI-26SEP16 settled ``B75.5`` (the venue's interval [75, 76]) YES, and
    ``B77.5`` ([77, 78]) and ``T78`` (">78") NO — so Chicago's high that day was in
    [75, 76). 75.5°F is inside that interval and is the value driven through the
    real settler below.
    """

    observed_high_f: float | None = 75.5
    observed_low_f: float | None = 60.0
    precipitation_in: float | None = 0.0
    snowfall_in: float | None = 0.0


class TestItCanActuallyFail:
    """Real settler, real venue determinations, synthetic observation.

    **This class used to pin the BUGGY settler** — ``assert report.mismatches == 3``,
    naming the three contracts of ``KXHIGHCHI-26SEP16`` that the ticker-letter reading
    got wrong: ``T71`` read as "at or above" where the venue settles "less than 71",
    and ``B75.5`` / ``B77.5`` read as bounds where the venue's are the intervals
    [75, 76] and [77, 78]. Its docstring instructed the PR that fixed the settler to
    update it here, with the expected mismatch set becoming empty and the fixture
    becoming a regression guard, and not to repair it by stubbing the settler or
    relaxing the assertion. That is what the tests below do.

    ``_make_weather_settler`` no longer derives an outcome at all: it settles on the
    venue's determination. So the fixture's job has inverted. It used to prove the
    settler was wrong; it now proves the settler is right on the exact ladder that
    exposed the defect — and on the old code it goes red, because the old code
    reproduces the venue on only one of these four.

    Nothing about the settler is stubbed. The two things supplied are the two the
    settler reads from outside itself: the weather observation (as before) and the
    venue's captured determinations (new, and the same external fact the check reads).
    """

    @staticmethod
    def _venue_results() -> dict[str, str]:
        return {
            ticker: entry["market"]["result"]
            for ticker, entry in json.loads(_FIXTURE.read_text())["markets"].items()
        }

    @staticmethod
    def _fake_determination_db(venue: dict[str, str]):
        """A db handle answering the settler's verdict lookup from the fixture.

        Shaped like the real query's result — one row per ticker carrying the DISTINCT
        usable verdicts — so the settler's own contradiction handling stays live rather
        than being bypassed by a pre-digested ``{ticker: bool}`` mapping.
        """

        # Finality comes from the fixture's own venue status (all four markets are
        # `finalized`), as the real query splits verdicts by status (#2325, #2326) —
        # not from an assumption made here.
        status = {
            t: str(e["market"].get("status") or "").lower()
            for t, e in json.loads(_FIXTURE.read_text())["markets"].items()
        }

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                requested = set((params or (None, []))[1] or [])
                return [
                    {
                        "ticker": t,
                        "final_verdicts": [r] if status.get(t) == "finalized" else None,
                        "determined_verdicts": [r] if status.get(t) == "determined" else None,
                        "first_unfinalized_at": None,
                    }
                    for t, r in venue.items()
                    if t in requested
                ]

        return _Db()

    @classmethod
    def _our_outcomes(cls, monkeypatch, venue: dict[str, str]):
        import sibyl.domains.weather.data.nws_fetcher as nws

        class _FakeFetcher:
            async def fetch_observation(self, city, target_date):
                return _Obs()

            async def close(self):
                return None

        # `_make_weather_settler` imports NWSFetcher inside the factory function,
        # so patching the module attribute before constructing the settler is what
        # reaches it. This drives the PRODUCTION settle path — the parser, the
        # city→station map, the local-day gate — with nothing stubbed but the two
        # external facts it reads.
        monkeypatch.setattr(nws, "NWSFetcher", _FakeFetcher)
        from sibyl.cli.factory import _make_weather_settler

        settler = _make_weather_settler(cls._fake_determination_db(venue))
        return {cid: bool(outcome) for cid, outcome, *_ in settler(set(venue))}

    def test_the_real_settler_now_reproduces_the_venue_on_the_ladder_that_broke_it(
        self, monkeypatch
    ):
        # The inverted fixture. On the pre-fix settler this fails 3/4; the three it
        # missed are named in this class's docstring.
        venue = self._venue_results()
        ours = self._our_outcomes(monkeypatch, venue)
        assert set(ours) == set(venue), "the settler resolved a different contract set"
        assert ours == {cid: (result == "yes") for cid, result in venue.items()}

    def test_exactly_one_rung_of_the_event_settles_yes(self, monkeypatch):
        # The partition invariant, on real venue data. Pre-fix this event settled two
        # YES; the venue reports exactly one YES on 344 of 345 events measured.
        venue = self._venue_results()
        ours = self._our_outcomes(monkeypatch, venue)
        assert sum(1 for won in ours.values() if won) == 1

    def test_a_settled_row_that_inherited_the_verdict_is_excluded_not_counted_agreed(self):
        # The anti-tautology guard. A row settled ON the venue's determination agrees
        # with it by construction, so counting it as an agreement would let this check
        # certify itself green over a population where it cannot fail.
        venue = self._venue_results()
        rows = [
            _row(
                cid,
                venue[cid] == "yes",
                prediction_id=f"p-{cid}",
                settle_reason="venue_determination",
            )
            for cid in sorted(venue)
        ]
        dets = [_det(cid, venue[cid]) for cid in sorted(venue)]
        mod, report = _evaluate(rows, dets)

        assert report.inherited_rows == len(venue)
        assert report.agreements == 0
        assert report.compared == 0
        assert report.missing_rows == 0, "an inherited row is not missing evidence"
        assert report.verdict == mod.INSUFFICIENT
        # And it must not be laundered into a pass: "nothing to compare" is the claim.
        assert any("nothing to compare" in r for r in report.reasons)

    def test_the_check_can_still_fail_on_a_row_that_derived_its_own_outcome(self):
        # The half of `TestItCanActuallyFail` that must survive the settler change:
        # with a DERIVED row (settle_reason='forecast') that contradicts the venue,
        # the check still goes red. Without this, the class name stops being true.
        venue = self._venue_results()
        rows = [_row(cid, venue[cid] != "yes", prediction_id=f"p-{cid}") for cid in sorted(venue)]
        dets = [_det(cid, venue[cid]) for cid in sorted(venue)]
        _, report = _evaluate(rows, dets)

        assert report.verdict == "FAIL"
        assert report.mismatches == len(venue)
        assert report.agreements == 0

    def test_the_same_check_passes_when_our_outcomes_match_the_venue(self):
        # The counterfactual: if our settler agreed with the venue on these very
        # contracts, the check would be green. A check that fails on everything
        # is as useless as one that passes on everything.
        venue = {
            ticker: entry["market"]["result"]
            for ticker, entry in json.loads(_FIXTURE.read_text())["markets"].items()
        }
        rows = [_row(cid, venue[cid] == "yes", prediction_id=f"p-{cid}") for cid in sorted(venue)]
        dets = [_det(cid, venue[cid]) for cid in sorted(venue)]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "PASS"
        assert report.mismatches == 0
        assert report.venue_yes == 1 and report.venue_no == 3


# ---------------------------------------------------------------------------
# Coverage — the predicted death
# ---------------------------------------------------------------------------


class TestCoverageIsPartOfTheResult:
    def test_a_settled_row_with_no_capture_is_a_failure_not_an_excluded_row(self):
        rows = [_row("A", True), _row("B", False)]
        dets = [_det("A", "yes")]  # B was never captured
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"
        assert report.expected_rows == 2
        assert report.present_rows == 1
        assert report.missing_rows == 1
        assert report.state_counts["missing:no_capture"] == 1

    def test_every_fetch_failing_is_a_failure_named_as_such(self):
        rows = [_row("A", True)]
        dets = [_det("A", None, fetch_error="HTTP 503")]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"
        assert report.state_counts["missing:fetch_error"] == 1
        # The operator's first question about a red run is "which contract, and
        # why" — a bare count cannot tell a dead capture path from a redesign.
        assert "HTTP 503" in report.failure_details["missing:fetch_error"]
        assert "HTTP 503" in " ".join(report.reasons)

    def test_an_unverifiable_attachment_is_not_evidence(self):
        # Every field is venue-sourced and the record is still about a different
        # market: ADR-031's second defeat.
        rows = [_row("A", True)]
        dets = [_det("A", "yes", attachment="unverifiable", venue_ticker="SOMETHING-ELSE")]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"
        assert report.state_counts["missing:unverifiable_attachment"] == 1

    def test_we_settled_a_market_the_venue_had_not_is_a_failure(self):
        rows = [_row("A", True)]
        dets = [_det("A", "")]  # venue reports no verdict
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"
        assert report.state_counts["missing:venue_reported_no_verdict"] == 1

    def test_coverage_counts_are_reported_even_on_a_green_run(self):
        rows = [_row("A", True), _row("B", False)]
        dets = [_det("A", "yes"), _det("B", "no")]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "PASS"
        assert (report.expected_rows, report.present_rows, report.missing_rows) == (2, 2, 0)

    def test_the_denominator_is_the_ledger_not_the_determinations(self):
        # Ten settled rows, one determination: an inner join would report
        # "1 compared, 0 mismatches" and go green. The denominator must stay 10.
        rows = [_row(f"C{i}", True, prediction_id=f"p{i}") for i in range(10)]
        dets = [_det("C0", "yes")]
        _, report = _evaluate(rows, dets)
        assert report.expected_rows == 10
        assert report.missing_rows == 9
        assert report.verdict == "FAIL"


# ---------------------------------------------------------------------------
# Three states
# ---------------------------------------------------------------------------


class TestThreeStates:
    def test_empty_sample_is_insufficient_not_pass(self):
        mod, report = _evaluate([], [])
        assert report.verdict == "INSUFFICIENT"
        assert mod._EXIT_FOR_VERDICT[report.verdict] == 3

    def test_exit_codes_are_distinct_and_insufficient_is_not_zero(self):
        mod = _mod()
        assert mod._EXIT_FOR_VERDICT["PASS"] == 0
        assert mod._EXIT_FOR_VERDICT["FAIL"] == 2
        assert mod._EXIT_FOR_VERDICT["INSUFFICIENT"] == 3
        assert len(set(mod._EXIT_FOR_VERDICT.values())) == 3

    def test_a_stale_capture_path_is_insufficient_even_with_zero_mismatches(self):
        old = NOW - timedelta(days=30)
        rows = [_row("A", True), _row("B", False)]
        dets = [_det("A", "yes", fetched_at=old), _det("B", "no", fetched_at=old)]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "INSUFFICIENT"
        assert report.mismatches == 0
        assert report.capture_age_hours is not None and report.capture_age_hours > 700

    def test_a_failure_outranks_staleness(self):
        old = NOW - timedelta(days=30)
        rows = [_row("A", True), _row("B", False)]
        dets = [_det("A", "no", fetched_at=old), _det("B", "no", fetched_at=old)]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"

    def test_an_unreadable_verdict_never_passes_silently(self):
        rows = [_row("A", True), _row("B", False)]
        dets = [_det("A", "void"), _det("B", "no")]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"
        assert report.state_counts["unreadable_verdict"] == 1

    def test_two_captures_that_contradict_each_other_fail(self):
        rows = [_row("A", True)]
        dets = [
            _det("A", "yes", determination_id="d1"),
            _det("A", "no", determination_id="d2"),
        ]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"
        assert report.state_counts["captures_contradict"] == 1

    def test_a_null_outcome_on_a_settled_row_fails(self):
        rows = [_row("A", None)]
        dets = [_det("A", "yes")]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"
        assert report.state_counts["our_outcome_is_null"] == 1


# ---------------------------------------------------------------------------
# The disagreement region
# ---------------------------------------------------------------------------


class TestDisagreementRegion:
    def test_a_one_armed_sample_is_insufficient_however_green(self):
        # 50 settlements, all NO, all agreeing. A scorer that can only ever answer
        # NO is indistinguishable from a correct one here, so this is not evidence.
        rows = [_row(f"C{i}", False, prediction_id=f"p{i}") for i in range(50)]
        dets = [_det(f"C{i}", "no") for i in range(50)]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "INSUFFICIENT"
        assert report.agreements == 50
        assert report.mismatches == 0
        assert report.venue_yes == 0
        assert report.region_always_no == 0
        assert "both arms" in " ".join(report.reasons)

    def test_one_settlement_on_the_other_arm_makes_it_evidence(self):
        rows = [_row(f"C{i}", False, prediction_id=f"p{i}") for i in range(50)]
        dets = [_det(f"C{i}", "no") for i in range(50)]
        rows.append(_row("C50", True, prediction_id="p50"))
        dets.append(_det("C50", "yes"))
        _, report = _evaluate(rows, dets)
        assert report.verdict == "PASS"
        assert report.region_always_no == 1

    def test_min_arm_raises_the_bar(self):
        rows = [_row(f"C{i}", False, prediction_id=f"p{i}") for i in range(50)]
        dets = [_det(f"C{i}", "no") for i in range(50)]
        rows.append(_row("C50", True, prediction_id="p50"))
        dets.append(_det("C50", "yes"))
        _, report = _evaluate(rows, dets, min_arm=5)
        assert report.verdict == "INSUFFICIENT"

    def test_the_region_is_sized_over_distinct_contracts_not_rows(self):
        # Three ledger identities settling ONE contract is one observation, not
        # three. A row-weighted count would inflate the evidence by the number of
        # models holding an opinion.
        rows = [_row("A", True, prediction_id=f"p{i}") for i in range(3)]
        rows.append(_row("B", False, prediction_id="pB"))
        dets = [_det("A", "yes"), _det("B", "no")]
        _, report = _evaluate(rows, dets)
        assert report.expected_rows == 4
        assert report.distinct_contracts == 2
        assert report.region_inversion == 2
        assert report.venue_yes == 1 and report.venue_no == 1

    def test_the_boundary_region_is_reported_as_unsampled_not_as_zero(self):
        # The observation gap, made visible in the output: whether a settlement
        # fell close enough to the strike for a wrong station to flip it is a
        # question about the observed value, which this venue does not publish.
        rows = [_row("A", True), _row("B", False)]
        dets = [_det("A", "yes"), _det("B", "no")]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "PASS"
        assert "UNSAMPLED" in report.region_boundary
        assert "observation" in report.region_boundary


# ---------------------------------------------------------------------------
# Read-only, quarantine-visible
# ---------------------------------------------------------------------------


class TestQuarantineCannotHideEvidence:
    def test_quarantined_rows_are_compared_not_filtered(self):
        rows = [_row("A", True, quarantined=True), _row("B", False)]
        dets = [_det("A", "no"), _det("B", "no")]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "FAIL"
        assert report.mismatches == 1
        assert report.quarantined_rows == 1
        assert report.mismatch_examples[0]["quarantined"] is True

    def test_no_query_in_the_script_filters_on_quarantined(self):
        # Asserted against the SQL CONSTANTS, not the file text: the module
        # docstring quotes the forbidden clause in order to explain why it is
        # absent, and a whole-file grep would fire on the explanation.
        for sql_name in (
            "_LEDGER_SQL",
            "_DETERMINATION_SQL",
            "_FRESHNESS_SQL",
            "_VENUE_SETTLED_SQL",
        ):
            sql = getattr(_mod(), sql_name).upper()
            assert "COALESCE(QUARANTINED" not in sql
            assert "NOT QUARANTINED" not in sql
            assert "QUARANTINED = FALSE" not in sql
            assert "QUARANTINED IS" not in sql

    def test_the_script_issues_no_writes(self):
        source = _SCRIPT.read_text().upper()
        for verb in ("INSERT INTO", "UPDATE ", "DELETE FROM", "DROP ", "ALTER "):
            assert verb not in source, f"the check must be read-only; found {verb!r}"


# ---------------------------------------------------------------------------
# Rendering / JSON
# ---------------------------------------------------------------------------


class TestOutputShape:
    def test_the_render_names_coverage_and_the_region(self):
        mod, report = _evaluate([_row("A", True)], [_det("A", "yes")])
        text = mod._render(report, window_hours=720)
        for needle in (
            "VERDICT:",
            "expected rows",
            "missing determination",
            "disagreement region",
            "scorer stuck on NO",
            "wrong station/geometry",
            "newest usable capture",
            "newest compared settle",
        ):
            assert needle in text

    def test_to_dict_is_json_serialisable(self):
        _, report = _evaluate([_row("A", True)], [_det("A", "yes")])
        json.dumps(report.to_dict(), default=str)


# ---------------------------------------------------------------------------
# The DB / CLI boundary — added after a panel round in which SIX named mutations
# survived, every one of them living below `evaluate_agreement`. The pure
# comparison was well pinned; nothing exercised `_LEDGER_SQL`, `_load` or
# `main()`, so a narrowed denominator or a flipped CLI default was invisible.
# ---------------------------------------------------------------------------


class _FakeDb:
    """Records every query and replays canned rows by SQL identity."""

    def __init__(self, ledger=None, determinations=None, freshness=None, orphans=None):
        self.queries: list[tuple[str, tuple]] = []
        self._ledger = ledger or []
        self._determinations = determinations or []
        self._freshness = freshness if freshness is not None else []
        self._orphans = orphans or []

    def fetch_all_dicts(self, query, params=None):
        self.queries.append((query, params))
        mod = _mod()
        if query is mod._LEDGER_SQL:
            return list(self._ledger)
        if query is mod._DETERMINATION_SQL:
            return list(self._determinations)
        if query is mod._FRESHNESS_SQL:
            return list(self._freshness)
        if query is mod._VENUE_SETTLED_SQL:
            return list(self._orphans)
        raise AssertionError(f"unexpected query: {query[:60]}")


class TestTheLedgerQueryIsThePopulation:
    """`_LEDGER_SQL` IS the denominator, so its predicates are part of the claim.

    Pinned as an exact clause list: a future edit that adds `AND outcome IS NOT
    NULL` or `AND settle_reason = 'forecast'` or a `LIMIT` narrows the denominator
    at the only layer that matters — production — while every test that calls
    `evaluate_agreement` with hand-built rows stays green.
    """

    @staticmethod
    def _clauses(sql: str) -> list[str]:
        body = " ".join(sql.upper().split("WHERE", 1)[1].split())
        return [c.strip() for c in body.split("AND") if c.strip()]

    def test_the_ledger_where_clause_is_exactly_these_predicates(self):
        clauses = self._clauses(_mod()._LEDGER_SQL)
        assert clauses == [
            "DOMAIN = %S",
            "SETTLED_AT IS NOT NULL",
            "NOT COALESCE(IS_BACKTEST, FALSE)",
            "SETTLED_AT >= %S ORDER BY SETTLED_AT",
        ], (
            "the denominator changed. Every predicate here narrows what the check "
            "can see; adding one is the untested inner join one layer down."
        )

    def test_the_ledger_query_has_no_limit_and_no_join(self):
        sql = _mod()._LEDGER_SQL.upper()
        assert "LIMIT" not in sql
        assert "JOIN" not in sql
        assert "VENUE_DETERMINATION" not in sql

    def test_the_orphan_query_ignores_backtest_rows(self):
        # Without this a backtest row suppresses a real orphan.
        sql = _mod()._VENUE_SETTLED_SQL.upper()
        assert "NOT COALESCE(L.IS_BACKTEST, FALSE)" in sql

    def test_the_orphan_query_reads_only_tickers_with_a_ledger_row(self):
        # verify_semantics F3 (2026-10-18): a never-traded market (the live trader's
        # configured arm captures those) has nothing for our settler to resolve, so the
        # caveat's "our settler is not resolving" would be false of it. The behaviour is
        # pinned on real PG (tests/integration/test_finalized_reask_pg.py); this pins the
        # clause, and that the backtest exclusion rides inside it.
        sql = " ".join(_mod()._VENUE_SETTLED_SQL.upper().split())
        assert (
            "AND EXISTS (SELECT 1 FROM ALPHA_EVENT_LEDGER O WHERE O.CONTRACT_ID = "
            "D.REQUESTED_TICKER AND NOT COALESCE(O.IS_BACKTEST, FALSE))"
        ) in sql

    def test_the_orphan_query_plans_without_nested_loops(self):
        # A per-ticker EXISTS probe cannot seek on `contract_id`: the crypto run never
        # finished. LOCAL, in the same execute as the SELECT, so the pool is unaffected.
        sql = " ".join(_mod()._VENUE_SETTLED_SQL.upper().split())
        assert sql.startswith(
            "SET LOCAL MAX_PARALLEL_WORKERS_PER_GATHER = 0; "
            "SET LOCAL ENABLE_NESTLOOP = OFF; SELECT DISTINCT"
        )

    def test_the_orphan_clause_touches_no_other_query(self):
        # Must-survive control: F3 narrows the informational orphan count ONLY. The
        # denominator (`_LEDGER_SQL`) and the freshness read stay as they were.
        mod = _mod()
        assert "EXISTS" not in mod._LEDGER_SQL.upper()
        assert "ALPHA_EVENT_LEDGER" not in mod._FRESHNESS_SQL.upper()


class TestLoadDoesNotNarrow:
    def test_every_ledger_row_survives_load_even_with_no_determination(self):
        # The inner join pushed one function UP from `_classify` — a panel-named
        # mutation that the pure-function tests could not see.
        mod = _mod()
        rows = [_row(f"C{i}", True, prediction_id=f"p{i}") for i in range(5)]
        db = _FakeDb(ledger=rows, determinations=[_det("C0", "yes")])
        ledger_rows, dets, orphans = mod._load(db, "weather", NOW - timedelta(hours=720))
        assert len(ledger_rows) == 5
        assert {r["contract_id"] for r in ledger_rows} == {f"C{i}" for i in range(5)}
        assert orphans == frozenset()

    def test_load_issues_the_ledger_query_first_and_keys_determinations_off_it(self):
        mod = _mod()
        rows = [_row("A", True), _row("B", False)]
        db = _FakeDb(ledger=rows, determinations=[])
        mod._load(db, "weather", NOW - timedelta(hours=720))
        assert db.queries[0][0] is mod._LEDGER_SQL
        assert db.queries[0][1] == ("weather", NOW - timedelta(hours=720))
        # The determination lookup is keyed on the ledger's own contract ids.
        assert db.queries[1][0] is mod._DETERMINATION_SQL
        assert db.queries[1][1] == (["A", "B"],)

    def test_freshness_rows_are_deduped_on_the_primary_key(self):
        mod = _mod()
        shared = _det("A", "yes", determination_id="d1")
        db = _FakeDb(ledger=[_row("A", True)], determinations=[shared], freshness=[dict(shared)])
        _, dets, _ = mod._load(db, "weather", NOW - timedelta(hours=720))
        assert len(dets) == 1

    def test_freshness_rows_for_other_contracts_are_added(self):
        mod = _mod()
        db = _FakeDb(
            ledger=[_row("A", True)],
            determinations=[_det("A", "yes", determination_id="d1")],
            freshness=[_det("Z", "", determination_id="d2")],
        )
        _, dets, _ = mod._load(db, "weather", NOW - timedelta(hours=720))
        assert {d["determination_id"] for d in dets} == {"d1", "d2"}


class TestMainEndToEnd:
    """`main()` was never invoked by any test, so its CLI defaults were unpinned."""

    @staticmethod
    def _run(monkeypatch, db, argv=None):
        import sibyl.db as sibyl_db

        monkeypatch.setattr(sibyl_db, "get_db", lambda: db)
        # The rows are pinned to NOW, so the run's clock must be too. Unpinned, every
        # fixture aged past the 48h freshness gates on 2026-09-19 16:00Z: the PASS case
        # went red, and the INSUFFICIENT cases kept passing on STALENESS — at
        # `--min-arm 0` the one-armed case still returned 3, so it guarded nothing.
        mod = _mod()
        monkeypatch.setattr(mod, "_utcnow", lambda: NOW)
        return mod.main(argv or [])

    def test_main_returns_two_on_a_disagreement(self, monkeypatch):
        db = _FakeDb(ledger=[_row("A", True)], determinations=[_det("A", "no")])
        assert self._run(monkeypatch, db) == 2

    def test_main_returns_three_on_a_one_armed_sample(self, monkeypatch):
        # The CLI default for --min-arm must be 1. At 0 this run would be PASS.
        rows = [_row(f"C{i}", False, prediction_id=f"p{i}") for i in range(4)]
        dets = [_det(f"C{i}", "no") for i in range(4)]
        assert self._run(monkeypatch, _FakeDb(ledger=rows, determinations=dets)) == 3

    def test_main_returns_zero_when_both_arms_agree(self, monkeypatch):
        rows = [_row("A", True), _row("B", False)]
        dets = [_det("A", "yes"), _det("B", "no")]
        assert self._run(monkeypatch, _FakeDb(ledger=rows, determinations=dets)) == 0

    def test_main_returns_three_on_an_empty_window(self, monkeypatch):
        assert self._run(monkeypatch, _FakeDb()) == 3

    def test_main_writes_the_json_artifact(self, monkeypatch, tmp_path):
        out = tmp_path / "r.json"
        db = _FakeDb(ledger=[_row("A", True)], determinations=[_det("A", "yes")])
        self._run(monkeypatch, db, ["--json", str(out)])
        payload = json.loads(out.read_text())
        assert payload["verdict"] in {"PASS", "FAIL", "INSUFFICIENT"}
        assert "expected_rows" in payload and "region_inversion" in payload


class TestTheReaderDoesNotInterpretVenueBytes:
    def test_a_mixed_case_verdict_is_unreadable_not_silently_folded(self):
        # Case folding in the READER would let a venue rebrand to "Yes" pass
        # silently instead of failing loudly — the fetcher's verbatim-case tests
        # do not reach this code path.
        _, report = _evaluate(
            [_row("A", True), _row("B", False)], [_det("A", "Yes"), _det("B", "no")]
        )
        assert report.verdict == "FAIL"
        assert report.state_counts["unreadable_verdict"] == 1

    def test_the_reader_imports_nothing_that_decides_a_settlement(self):
        # A reader that reuses the crypto settle path's resolver is the same
        # circularity as a decode path that does.
        import ast

        names: set[str] = set()
        for node in ast.walk(ast.parse(_SCRIPT.read_text())):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module)
        forbidden = (
            "sibyl.domains",
            "sibyl.exchanges",
            "sibyl.markets",
            "sibyl.learning",
            "sibyl.execution",
            "sibyl.cli",
            "sibyl.monitoring",
            "sibyl.reality",
        )
        assert sorted(n for n in names if n.startswith(forbidden)) == []


class TestFreshnessIsMeasuredOverUsableCaptures:
    def test_a_recent_failed_capture_does_not_rescue_stale_successes(self):
        # A capture path whose every fetch fails still writes rows. Counting them
        # as freshness would let a heartbeat of errors certify a dead decode path.
        old = NOW - timedelta(days=30)
        rows = [_row("A", True), _row("B", False)]
        dets = [
            _det("A", "yes", fetched_at=old, determination_id="d1"),
            _det("B", "no", fetched_at=old, determination_id="d2"),
            _det("Z", None, fetch_error="HTTP 503", fetched_at=FRESH, determination_id="d3"),
        ]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "INSUFFICIENT"
        assert report.capture_age_hours is not None and report.capture_age_hours > 700

    def test_an_unmeasurable_capture_age_is_insufficient_not_silence(self):
        # The staleness gate is `capture_age_hours is not None and ...`. A driver
        # that hands back strings would empty the isinstance filter and switch the
        # gate off without a sound.
        rows = [_row("A", True), _row("B", False)]
        dets = [
            _det("A", "yes", fetched_at="2026-09-17T16:00:00Z"),
            _det("B", "no", fetched_at="2026-09-17T16:00:00Z"),
        ]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "INSUFFICIENT"
        assert report.capture_age_unmeasurable is True
        assert "staleness gate cannot run" in " ".join(report.reasons)


class TestADeadSettlerIsNotGreen:
    def test_old_agreeing_rows_are_insufficient_not_pass(self):
        # The settler stops resolving anything; capture stays alive, so the
        # capture-age gate is satisfied by fresh captures of still-open markets.
        # Without the settlement-age gate this is PASS over a dead scorer.
        old = NOW - timedelta(days=20)
        rows = [_row("A", True), _row("B", False)]
        for row in rows:
            row["settled_at"] = old
        dets = [
            _det("A", "yes"),
            _det("B", "no"),
            _det("OPEN-1", "", determination_id="d9"),  # a live capture of an open market
        ]
        _, report = _evaluate(rows, dets)
        assert report.verdict == "INSUFFICIENT"
        assert report.settlement_age_hours is not None and report.settlement_age_hours > 400
        assert "settle path may be dead" in " ".join(report.reasons)

    def test_a_recent_settlement_still_passes(self):
        rows = [_row("A", True), _row("B", False)]
        _, report = _evaluate(rows, [_det("A", "yes"), _det("B", "no")])
        assert report.verdict == "PASS"
        assert report.settlement_age_hours is not None and report.settlement_age_hours < 2


class TestTheSettleGateCannotDisableItselfInSilence:
    """The settle-side twin of `capture_age_unmeasurable`.

    A second review round pointed out that shipping one staleness gate with a
    silent-disable guard and its twin without one is the same hole with a shorter
    reach. `_LEDGER_SQL` already requires `settled_at IS NOT NULL`, so a compared
    row whose value is not a datetime is MORE anomalous than a missing capture
    timestamp, not less.
    """

    def test_compared_rows_with_unreadable_settled_at_are_insufficient(self):
        rows = [_row("A", True), _row("B", False)]
        for row in rows:
            row["settled_at"] = "2026-09-17T17:00:00Z"  # a string, not a datetime
        _, report = _evaluate(rows, [_det("A", "yes"), _det("B", "no")])
        assert report.verdict == "INSUFFICIENT"
        assert report.settlement_age_unmeasurable is True
        assert report.settlement_age_hours is None
        assert "settle-path staleness gate cannot run" in " ".join(report.reasons)

    def test_an_empty_compared_set_does_not_raise_the_flag(self):
        # `compared == 0` is already INSUFFICIENT for its own reason; the
        # unmeasurable flag must not fire on a sample that has nothing in it.
        _, report = _evaluate([], [])
        assert report.verdict == "INSUFFICIENT"
        assert report.settlement_age_unmeasurable is False
        assert "nothing to compare" in " ".join(report.reasons)

    def test_the_render_flags_both_unmeasurable_ages(self):
        mod = _mod()
        rows = [_row("A", True), _row("B", False)]
        for row in rows:
            row["settled_at"] = "not-a-datetime"
        _, report = _evaluate(rows, [_det("A", "yes"), _det("B", "no")])
        text = mod._render(report, window_hours=720)
        assert "[UNMEASURABLE]" in text

    def test_the_report_counts_usable_determinations_separately(self):
        # The header used to say "usable captures only" over a count of ALL rows.
        rows = [_row("A", True), _row("B", False)]
        dets = [
            _det("A", "yes"),
            _det("B", "no"),
            _det("Z", None, fetch_error="HTTP 503", determination_id="d9"),
        ]
        _, report = _evaluate(rows, dets)
        assert report.determinations_seen == 3
        assert report.usable_determinations_seen == 2
        text = _mod()._render(report, window_hours=720)
        assert "3 (all rows, 2 usable)" in text


class TestInheritedStillHasToShowItsEvidence:
    """An INHERITED row is excused the COMPARISON, not the evidence.

    The tautology argument — "no property of the capture can make 'the venue agrees
    with the venue' informative" — justifies skipping the outcome comparison. It does
    not justify skipping the question of whether a capture exists. A row claiming venue
    provenance with nothing usable behind it is an unverifiable claim, and it is the
    one shape in which a settler bug that stamped the wrong `settle_reason`, or a
    hand-written correction, would be invisible to this check.
    """

    def test_an_inherited_row_with_no_usable_capture_fails(self):
        mod = _mod()
        rows = [_row("A", True, settle_reason="venue_determination")]
        # A capture exists but is misattached — the venue answered about a DIFFERENT
        # market, which ADR-031 §1.0 says is not evidence about this one.
        dets = [_det("A", "yes", attachment="unverifiable")]
        _, report = _evaluate(rows, dets)

        assert report.state_counts.get(mod.INHERITED_UNVERIFIABLE) == 1
        assert report.inherited_rows == 0, "it did not inherit anything checkable"
        assert report.verdict == "FAIL"

    def test_an_inherited_row_with_no_capture_at_all_fails(self):
        mod = _mod()
        rows = [_row("A", True, settle_reason="venue_determination")]
        _, report = _evaluate(rows, [])

        assert report.state_counts.get(mod.INHERITED_UNVERIFIABLE) == 1
        assert report.verdict == "FAIL"

    def test_an_inherited_row_backed_by_a_usable_capture_is_excluded_not_failed(self):
        # The control that must stay green: real provenance, so INHERITED is correct
        # and the row leaves the comparison rather than failing it.
        mod = _mod()
        rows = [_row("A", True, settle_reason="venue_determination")]
        dets = [_det("A", "yes")]
        _, report = _evaluate(rows, dets)

        assert report.state_counts.get(mod.INHERITED) == 1
        assert report.state_counts.get(mod.INHERITED_UNVERIFIABLE) is None
        assert report.inherited_rows == 1
        assert report.compared == 0
        assert report.verdict == mod.INSUFFICIENT


class TestInheritedIsJudgedOnItsCopy:
    """A row that SAYS it copied the venue's verdict must HOLD that verdict.

    Before 2026-09-24 an inherited row with any usable capture left the check as
    INHERITED without its outcome ever being read, so a copy defect — an inverted
    settler, a correction run against the wrong capture, a later writer that changed
    `outcome` and left `settle_reason` alone — was invisible (ADR-026 R2a; panel
    round 1 on #2317). Run against main's script on 2026-09-24, every must-fail case
    below failed its first assertion because the row classified INHERITED. Both
    directions are pinned, because a check that only compared one arm would pass a
    settler stuck on the other.
    """

    @pytest.mark.parametrize(
        ("ours", "venue"),
        [(True, "no"), (False, "yes")],
        ids=["holds-YES-venue-said-NO", "holds-NO-venue-said-YES"],
    )
    def test_an_inherited_row_holding_the_opposite_verdict_fails(self, ours, venue):
        mod = _mod()
        rows = [_row("A", ours, settle_reason="venue_determination")]
        _, report = _evaluate(rows, [_det("A", venue)])

        assert report.state_counts == {mod.INHERITED_MISMATCH: 1}
        assert report.verdict == mod.FAIL
        assert report.inherited_mismatches == 1
        assert report.inherited_rows == 0, "a copy defect is not an excluded inherited row"
        # It HAS a usable determination; calling it missing names the wrong defect.
        assert report.missing_rows == 0
        assert any(mod.INHERITED_MISMATCH in r for r in report.reasons)
        detail = report.failure_details[mod.INHERITED_MISMATCH]
        # The operator's first question is "held what, against what" — the detail must
        # say both, not only that a copy is wrong (round 2 on #2317: a constant detail
        # string survived the suite).
        assert detail.startswith("A:")
        assert f"holds {ours}" in detail and f"settled {venue!r}" in detail, detail

    @pytest.mark.parametrize(
        ("ours", "venue"),
        [(True, "yes"), (False, "no")],
        ids=["holds-YES-venue-said-YES", "holds-NO-venue-said-NO"],
    )
    def test_control_an_inherited_row_holding_its_verdict_stays_excluded(self, ours, venue):
        # Must stay green on BOTH arms: without the NO arm, a fix that compared
        # only `ours is True` would pass this class.
        mod = _mod()
        rows = [_row("A", ours, settle_reason="venue_determination")]
        _, report = _evaluate(rows, [_det("A", venue)])

        assert report.state_counts == {mod.INHERITED: 1}
        assert report.inherited_rows == 1
        assert report.inherited_mismatches == 0
        assert report.missing_rows == 0
        assert report.verdict == mod.INSUFFICIENT

    def test_an_inherited_row_whose_captures_contradict_fails(self):
        # "No capture that contradicts it" (R2a). Which verdict did it copy? The
        # table alone cannot say, so it refuses rather than picking one.
        mod = _mod()
        rows = [_row("A", True, settle_reason="venue_determination")]
        dets = [
            _det("A", "yes", fetched_at=FRESH),
            _det("A", "no", fetched_at=FRESH - timedelta(hours=2)),
        ]
        _, report = _evaluate(rows, dets)

        assert report.state_counts == {mod.UNSTABLE: 1}
        assert report.verdict == mod.FAIL

    def test_an_inherited_row_whose_only_verdict_is_unreadable_fails(self):
        # A usable capture whose result is neither yes nor no cannot have been copied
        # into a boolean faithfully.
        mod = _mod()
        rows = [_row("A", False, settle_reason="venue_determination")]
        _, report = _evaluate(rows, [_det("A", "void")])

        assert report.state_counts == {mod.UNREADABLE: 1}
        assert report.verdict == mod.FAIL

    @pytest.mark.parametrize("venue", ["yes", "no"])
    def test_an_inherited_row_with_a_null_outcome_fails(self, venue):
        # Both arms: against a venue NO, bool(None) is False and would "agree" if the
        # NULL check ever moved below the copy comparison.
        mod = _mod()
        rows = [_row("A", None, settle_reason="venue_determination")]
        _, report = _evaluate(rows, [_det("A", venue)])

        assert report.state_counts == {mod.OURS_MISSING: 1}
        assert report.verdict == mod.FAIL

    @pytest.mark.parametrize(
        ("ours", "venue"),
        [(False, "yes"), (True, "no")],
        ids=["holds-NO-venue-said-YES", "holds-YES-venue-said-NO"],
    )
    def test_a_quarantined_inherited_row_is_judged_on_its_copy_too(self, ours, venue):
        # Quarantined rows are compared, never filtered (TestQuarantinedRows...); a
        # flag must not become an exemption from the copy check (round 2 on #2317,
        # OpenAI: "and not quarantined" on the comparison survived the suite). Both
        # directions: round 3 showed an exemption for quarantined rows holding YES
        # alone survived a one-arm test.
        mod = _mod()
        rows = [_row("A", ours, settle_reason="venue_determination", quarantined=True)]
        _, report = _evaluate(rows, [_det("A", venue)])

        assert report.state_counts == {mod.INHERITED_MISMATCH: 1}
        assert report.quarantined_rows == 1
        assert report.verdict == mod.FAIL

    @pytest.mark.parametrize("settle_reason", ["forecast", "venue_determination"])
    def test_two_captures_that_agree_are_one_verdict_not_a_contradiction(self, settle_reason):
        # A market captured twice with the same answer is ordinary (a re-fetch, #2325's
        # recapture). Only DIFFERENT answers are a contradiction (round 2 on #2317:
        # keeping duplicates survived the suite, and would fail every re-fetched row).
        mod = _mod()
        rows = [_row("A", True, settle_reason=settle_reason)]
        dets = [
            _det("A", "yes", fetched_at=FRESH),
            _det("A", "yes", fetched_at=FRESH - timedelta(hours=3)),
        ]
        _, report = _evaluate(rows, dets)

        expected = mod.AGREE if settle_reason == "forecast" else mod.INHERITED
        assert report.state_counts == {expected: 1}

    def test_one_bad_copy_fails_a_population_that_otherwise_passes(self):
        # The case that matters in production: thousands of faithful copies and
        # agreeing derived rows must not dilute one inverted copy into a pass.
        mod = _mod()
        rows = [
            _row("D1", True, prediction_id="d1"),
            _row("D2", False, prediction_id="d2"),
            _row("I1", True, prediction_id="i1", settle_reason="venue_determination"),
            _row("I2", False, prediction_id="i2", settle_reason="venue_determination"),
            _row("BAD", False, prediction_id="bad", settle_reason="venue_determination"),
        ]
        dets = [
            _det("D1", "yes"),
            _det("D2", "no"),
            _det("I1", "yes"),
            _det("I2", "no"),
            _det("BAD", "yes"),
        ]
        _, report = _evaluate(rows, dets)

        assert report.state_counts == {mod.AGREE: 2, mod.INHERITED: 2, mod.INHERITED_MISMATCH: 1}
        assert report.verdict == mod.FAIL
        assert report.compared == 2, "inherited rows, faithful or not, are never compared"
        assert report.missing_rows == 0


class TestFinalityIsTheVerdict:
    """#2325: the check reads a verdict exactly as the settler now does."""

    def test_the_mirrored_inherited_reasons_match_the_store(self):
        # A mirror, because this reader may import nothing from `sibyl.reality`.
        from sibyl.reality.determination_store import INHERITED_SETTLE_REASONS

        assert _mod().INHERITED_SETTLE_REASONS == INHERITED_SETTLE_REASONS

    @pytest.mark.parametrize(
        ("ours", "state"),
        [(False, "inherited_from_venue"), (True, "inherited_but_disagrees")],
        ids=["holds-it", "holds-the-opposite"],
    )
    def test_a_row_settled_on_an_unfinalized_verdict_is_judged_as_inherited(self, ours, state):
        # Copied from the venue before it finalized — still a copy, still judged on it.
        rows = [_row("A", ours, settle_reason="venue_determined_unfinalized")]
        _, report = _evaluate(rows, [_det("A", "no", venue_status="determined")])
        assert report.state_counts == {state: 1}

    @pytest.mark.parametrize("settle_reason", ["forecast", "venue_determination"])
    def test_a_finalized_capture_supersedes_a_different_determined_one(self, settle_reason):
        # The venue restated between the two states. That is not a contradiction.
        mod = _mod()
        rows = [_row("A", False, settle_reason=settle_reason)]
        dets = [
            _det("A", "yes", venue_status="determined", fetched_at=FRESH - timedelta(hours=5)),
            _det("A", "no", venue_status="finalized", fetched_at=FRESH),
        ]
        _, report = _evaluate(rows, dets)
        expected = mod.AGREE if settle_reason == "forecast" else mod.INHERITED
        assert report.state_counts == {expected: 1}

    @pytest.mark.parametrize("status", ["finalized", "determined"])
    def test_captures_of_the_same_finality_that_disagree_are_still_a_contradiction(self, status):
        mod = _mod()
        rows = [_row("A", True)]
        dets = [
            _det("A", "yes", venue_status=status, fetched_at=FRESH),
            _det("A", "no", venue_status=status, fetched_at=FRESH - timedelta(hours=2)),
        ]
        _, report = _evaluate(rows, dets)
        assert report.state_counts == {mod.UNSTABLE: 1}


class TestTheCheckReadsStatusLikeTheSettler:
    """#2326 round 2: finalized first, else determined, else neither — withheld by the
    settler, UNREADABLE here; and the 24h fallback is counted in every report."""

    def test_a_determined_only_capture_is_read_as_the_verdict(self):
        mod = _mod()
        _, report = _evaluate([_row("A", True)], [_det("A", "yes", venue_status="determined")])
        assert report.state_counts == {mod.AGREE: 1}

    @pytest.mark.parametrize("status", [None, "open", "settled"])
    def test_a_capture_neither_finalized_nor_determined_is_unreadable(self, status):
        mod = _mod()
        _, report = _evaluate([_row("A", True)], [_det("A", "yes", venue_status=status)])
        assert report.state_counts == {mod.UNREADABLE: 1}
        assert "finalized or determined" in report.failure_details[mod.UNREADABLE]

    def test_the_report_counts_rows_settled_on_the_fallback(self):
        # Asymmetric on purpose: with one row of each reason, a counter keyed on the
        # WRONG reason also reads 1 (the round-2 sweep's survivor).
        rows = [
            _row("A", True, prediction_id="a", settle_reason="venue_determined_unfinalized"),
            _row("B", False, prediction_id="b", settle_reason="venue_determination"),
            _row("C", True, prediction_id="c", settle_reason="venue_determination"),
        ]
        dets = [_det("A", "yes", venue_status="determined"), _det("B", "no"), _det("C", "yes")]
        mod, report = _evaluate(rows, dets)
        assert report.inherited_rows == 3
        assert report.inherited_unfinalized == 1
        assert "24h-fallback settles    : 1" in mod._render(report, window_hours=24.0)

    def test_a_fallback_copy_the_venue_later_finalized_the_other_way_is_still_counted(self):
        """#2326 round 2 (OpenAI): the count was of faithful copies only, so the one use
        of the fallback that went WRONG — determined `yes`, settled YES after 24h, then
        finalized `no` — left the fallback count and showed only as a copy defect."""
        rows = [
            _row("A", True, prediction_id="a", settle_reason="venue_determined_unfinalized"),
            _row("B", False, prediction_id="b", settle_reason="venue_determined_unfinalized"),
            _row("C", True, prediction_id="c", settle_reason="venue_determination"),
        ]
        dets = [
            _det("A", "yes", venue_status="determined", fetched_at=FRESH - timedelta(hours=30)),
            _det("A", "no", venue_status="finalized", fetched_at=FRESH),
            _det("B", "no", venue_status="determined"),
            _det("C", "yes"),
        ]
        mod, report = _evaluate(rows, dets)
        assert report.state_counts == {mod.INHERITED_MISMATCH: 1, mod.INHERITED: 2}
        assert report.inherited_unfinalized == 2
        assert "24h-fallback settles    : 2" in mod._render(report, window_hours=24.0)

    def test_a_determined_verdict_beside_a_capture_at_another_status_is_the_verdict(self):
        """#2326 round 2 (OpenAI, DeepSeek, Kimi): the settler once aggregated EVERY usable
        capture and read determined `yes` + open `no` as a contradiction, while this
        check read only the determined one. Both now read the determined one; the settler
        half is pinned against Postgres (test_venue_verdicts_reads_finality_from_postgres)."""
        mod = _mod()
        dets = [
            _det("A", "no", venue_status="open", fetched_at=FRESH - timedelta(hours=3)),
            _det("A", "yes", venue_status="determined", fetched_at=FRESH),
        ]
        _, report = _evaluate([_row("A", True)], dets)
        assert report.state_counts == {mod.AGREE: 1}

    def test_the_unreadable_statuses_are_listed_in_a_stable_order(self):
        # An operator diffs two runs' reasons; a set's iteration order is not stable.
        mod = _mod()
        dets = [
            _det("A", "yes", venue_status=s, fetched_at=FRESH - timedelta(minutes=i))
            for i, s in enumerate(["open", "settled", "active", "closed"])
        ]
        _, report = _evaluate([_row("A", True)], dets)
        assert "['active', 'closed', 'open', 'settled']" in report.failure_details[mod.UNREADABLE]


# ---------------------------------------------------------------------------
# #2349 tripwire: an UNLABELLED venue copy is counted and warned, never a verdict
# ---------------------------------------------------------------------------

EPOCH = datetime(2026, 9, 23, 23, 53, tzinfo=UTC)  # gmk pulled #2313
LATER_NOW = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)


def _settled(contract_id, outcome, settled_at, *, settle_reason=None, prediction_id=None):
    row = _row(
        contract_id, outcome, prediction_id=prediction_id or f"p-{contract_id}",
        settle_reason=settle_reason,
    )  # fmt: skip
    row["settled_at"] = settled_at
    return row


def _two_armed(null_row):
    """A PASS-shaped sample (both arms, fresh captures, fresh settles, all agreeing)
    that also carries ``null_row``: the verdict must not care about the tripwire."""
    fresh = LATER_NOW - timedelta(hours=2)
    rows = [
        _settled("Y", True, LATER_NOW - timedelta(hours=3), settle_reason="forecast"),
        _settled("N", False, LATER_NOW - timedelta(hours=3), settle_reason="forecast"),
        null_row,
    ]
    dets = [
        _det("Y", "yes", fetched_at=fresh),
        _det("N", "no", fetched_at=fresh),
        _det(null_row["contract_id"], "yes" if null_row["outcome"] else "no", fetched_at=fresh),
    ]
    return rows, dets


class TestUnlabelledVenueCopiesAreCountedNotFailed:
    """After #2313 the weather settler only COPIES the venue, so a weather row settled
    after gmk's pull with settle_reason NULL is a copy the position path did not label
    (#2349). It is compared as a derived verdict, i.e. an AGREE the venue gave itself.
    The check COUNTS it and WARNS; it is never a verdict state (a known, provable set)."""

    @pytest.mark.parametrize("reason", [None, ""], ids=["null", "empty"])
    def test_an_unlabelled_row_after_the_epoch_is_counted_and_the_verdict_is_untouched(
        self, reason
    ):
        # An empty reason names no provenance either.
        mod = _mod()
        rows, dets = _two_armed(
            _settled("C", True, LATER_NOW - timedelta(hours=3), settle_reason=reason)
        )
        report = mod.evaluate_agreement(rows, dets, domain="weather", now=LATER_NOW)
        assert report.unlabelled_copies_after_epoch == 1
        assert report.verdict == "PASS", report.reasons

    @pytest.mark.parametrize(
        ("offset", "counted"),
        [(timedelta(seconds=-1), 0), (timedelta(0), 0), (timedelta(seconds=1), 1)],
        ids=["before", "at", "after"],
    )
    def test_only_rows_settled_strictly_after_the_epoch_count(self, offset, counted):
        # Before the pull a NULL row is a genuine DERIVED verdict (NWS), exactly what
        # the check exists to compare: it must not be counted.
        mod = _mod()
        rows, dets = _two_armed(_settled("C", True, EPOCH + offset))
        report = mod.evaluate_agreement(rows, dets, domain="weather", now=LATER_NOW)
        assert report.unlabelled_copies_after_epoch == counted

    @pytest.mark.parametrize("reason", ["venue_determination", "forecast"])
    def test_a_row_that_names_its_reason_is_not_counted(self, reason):
        mod = _mod()
        rows, dets = _two_armed(
            _settled("C", True, LATER_NOW - timedelta(hours=3), settle_reason=reason)
        )
        report = mod.evaluate_agreement(rows, dets, domain="weather", now=LATER_NOW)
        assert report.unlabelled_copies_after_epoch == 0

    def test_the_epoch_is_a_weather_fact_and_other_domains_are_not_counted(self):
        mod = _mod()
        rows, dets = _two_armed(_settled("C", True, LATER_NOW - timedelta(hours=3)))
        report = mod.evaluate_agreement(rows, dets, domain="economics", now=LATER_NOW)
        assert report.unlabelled_copies_after_epoch == 0

    @pytest.mark.parametrize("settled_at", ["2026-09-25T12:00:00Z", None], ids=["string", "none"])
    def test_a_settled_at_that_is_not_a_datetime_is_not_counted_and_never_crashes(self, settled_at):
        # r1 (M2): the tripwire must never be the thing that takes the check down.
        mod = _mod()
        rows, dets = _two_armed(_settled("C", True, LATER_NOW - timedelta(hours=3)))
        rows.append(_settled("D", True, settled_at))
        report = mod.evaluate_agreement(rows, dets, domain="weather", now=LATER_NOW)
        assert report.unlabelled_copies_after_epoch == 1  # C only

    @pytest.mark.parametrize(
        ("naive", "after"),
        [(datetime(2026, 9, 23, 23, 54), True), (datetime(2026, 9, 23, 23, 52), False)],
        ids=["naive-after", "naive-before"],
    )
    def test_a_naive_settled_at_is_read_as_utc(self, naive, after):
        # r1 (Kimi): the column is UTC; a naive value compared with the aware epoch would
        # raise. It is read as UTC, so the boundary holds for it too.
        assert _mod()._settled_after_epoch(naive) is after

    def test_main_warns_prints_the_count_and_keeps_the_exit_code(
        self, monkeypatch, capsys, tmp_path
    ):
        import sibyl.db as sibyl_db

        mod = _mod()
        rows, dets = _two_armed(_settled("C", True, LATER_NOW - timedelta(hours=3)))
        db = _FakeDb(ledger=rows, determinations=dets)
        monkeypatch.setattr(sibyl_db, "get_db", lambda: db)
        monkeypatch.setattr(mod, "_utcnow", lambda: LATER_NOW)
        out_json = tmp_path / "r.json"
        assert mod.main(["--json", str(out_json)]) == 0  # PASS stays PASS
        out = capsys.readouterr().out
        assert "WARN: 1 weather row(s) settled after 2026-09-23T23:53:00+00:00" in out
        assert (
            "unlabelled venue copies   : 1 "
            "(settle_reason NULL/empty after 2026-09-23T23:53:00+00:00; informational, WARN)"
        ) in out
        assert json.loads(out_json.read_text())["unlabelled_copies_after_epoch"] == 1

    def test_main_is_silent_when_there_is_nothing_to_count(self, monkeypatch, capsys):
        import sibyl.db as sibyl_db

        mod = _mod()
        rows, dets = _two_armed(
            _settled("C", True, LATER_NOW - timedelta(hours=3), settle_reason="forecast")
        )
        monkeypatch.setattr(sibyl_db, "get_db", lambda: _FakeDb(ledger=rows, determinations=dets))
        monkeypatch.setattr(mod, "_utcnow", lambda: LATER_NOW)
        assert mod.main([]) == 0
        assert "WARN" not in capsys.readouterr().out


class TestTheLastFairPriceCount:
    """#2393: finalized scalar captures, counted per CONTRACT in their own report field, and
    never in ``state_counts`` (a per-row partition R1 sums)."""

    def test_the_render_shows_the_count(self):
        mod, report = _evaluate([_row("A", True)], [_det("A", "yes"), _det("S", "scalar")])
        assert report.venue_settled_scalar == 1
        assert "venue settled at a price  : 1 contract(s)" in mod._render(report, window_hours=720)

    @pytest.mark.parametrize(
        "det",
        [
            _det("S", "scalar", venue_status="determined"),
            _det("S", "scalar", fetch_error="HTTP 500"),
            _det("S", "scalar", attachment="unverifiable"),
        ],
        ids=["determined-only", "failed-fetch", "unverifiable"],
    )
    def test_only_a_usable_finalized_scalar_counts(self, det):
        _, report = _evaluate([_row("A", True)], [_det("A", "yes"), det])
        assert report.venue_settled_scalar == 0

    def test_it_counts_contracts_not_captures_and_stays_out_of_the_row_partition(self):
        dets = [
            _det("A", "yes"),
            _det("S", "scalar", determination_id="s1"),
            _det("S", "scalar", determination_id="s2"),
        ]
        _, report = _evaluate([_row("A", True)], dets)
        assert report.venue_settled_scalar == 1
        assert sum(report.state_counts.values()) == report.expected_rows == 1


class TestTheOrphanCaveatCountsSettlerFailuresOnly:
    """#2393 round 2: a last-fair-price cell has no settled ledger row by design (its
    record-only row is excluded), so it is not counted as a market the settler left open."""

    @staticmethod
    def _reasons(monkeypatch, tmp_path, orphans, freshness):
        import json as _json

        db = _FakeDb(  # both arms agree: a PASS, the only verdict that carries the caveat
            ledger=[_row("A", True), _row("B", False, prediction_id="p2")],
            determinations=[_det("A", "yes"), _det("B", "no")],
            freshness=freshness,
            orphans=[{"requested_ticker": t} for t in orphans],
        )
        out = tmp_path / "r.json"
        assert TestMainEndToEnd._run(monkeypatch, db, ["--json", str(out)]) == 0
        report = _json.loads(out.read_text())
        return report["venue_settled_ledger_open"], [
            r for r in report["reasons"] if r.startswith("CAVEAT")
        ]

    def test_an_excluded_priced_cell_alone_raises_no_caveat(self, monkeypatch, tmp_path):
        total, caveats = self._reasons(
            monkeypatch, tmp_path, ["S"], [_det("S", "scalar", determination_id="s1")]
        )
        assert (total, caveats) == (1, [])

    def test_a_settler_orphan_is_counted_and_the_priced_cell_named_apart(
        self, monkeypatch, tmp_path
    ):
        total, (caveat,) = self._reasons(
            monkeypatch, tmp_path, ["S", "O"], [_det("S", "scalar", determination_id="s1")]
        )
        assert total == 2
        assert caveat.startswith("CAVEAT: 1 market(s)")
        assert "Not counted: 1 last-fair-price cell(s)" in caveat

    def test_control_a_determined_only_scalar_orphan_is_still_a_settler_orphan(
        self, monkeypatch, tmp_path
    ):
        _, (caveat,) = self._reasons(
            monkeypatch,
            tmp_path,
            ["S"],
            [_det("S", "scalar", determination_id="s1", venue_status="determined")],
        )
        assert caveat.startswith("CAVEAT: 1 market(s)") and "Not counted" not in caveat


class TestTheOutcomeReviewIsNotCertified:
    """#2394 panel R1 G1: finalized YES -> disputed read ``agree`` (or
    ``inherited_from_venue``) and R1 counted the row covered. The check now implements
    the review chronology itself (ADR-031: not the store's reader) and names the row
    ``venue_under_review``, a FAILING state classified first."""

    C = "KXHIGHCHI-26SEP16-B75.5"
    T0 = NOW - timedelta(hours=6)

    def _caps(self, *spec, **kw):
        """``spec``: (venue_result, venue_status, hours after T0)."""
        return [
            _det(self.C, r, venue_status=s, fetched_at=self.T0 + timedelta(hours=h), **kw)
            for r, s, h in spec
        ]

    def _state(self, dets, *, settle_reason="forecast"):
        mod = _mod()
        return mod._classify(_row(self.C, True, settle_reason=settle_reason), dets)[0], mod

    @pytest.mark.parametrize("settle_reason", ["forecast", "venue_determination"])
    @pytest.mark.parametrize("result", ["", "yes", "no"])
    def test_a_review_after_a_finalized_verdict_is_not_certified(self, settle_reason, result):
        state, mod = self._state(
            self._caps(("yes", "finalized", 0), (result, "disputed", 1)),
            settle_reason=settle_reason,
        )
        assert state == mod.UNDER_REVIEW == "venue_under_review"
        assert mod.UNDER_REVIEW in mod._FAILING_STATES

    @pytest.mark.parametrize(
        ("final_after", "under"),
        [(None, True), (-1, True), (0, True), (1e-9, False), (2, False)],
        ids=["never", "before", "same-instant", "a-microsecond-later", "later"],
    )
    def test_only_a_strictly_later_finalized_capture_releases(self, final_after, under):
        dets = self._caps(("yes", "finalized", 0), ("", "disputed", 3))
        if final_after is not None:
            hours = 3 + (1 / 3_600_000_000 if final_after == 1e-9 else final_after)
            dets += self._caps(("yes", "finalized", hours))
        state, mod = self._state(dets)
        assert (state == mod.UNDER_REVIEW) is under, state
        if not under:
            assert state == mod.AGREE

    def test_amended_alone_is_under_review_and_named_ahead_of_no_verdict(self):
        state, mod = self._state(self._caps(("", "amended", 0)))
        assert state == mod.UNDER_REVIEW

    def test_a_review_after_the_release_reopens_it(self):
        """The LATEST review is the one a finalized capture must follow (sweep survivor:
        reading the earliest review released this market). CONTROL: the same captures
        without the second review are released."""
        released = self._caps(("yes", "finalized", 0), ("", "disputed", 1), ("yes", "finalized", 2))
        state, mod = self._state(released)
        assert state == mod.AGREE
        state, _ = self._state([*released, *self._caps(("", "amended", 3))])
        assert state == mod.UNDER_REVIEW

    def test_a_review_outranks_a_contradiction(self):
        dets = self._caps(("yes", "finalized", 0), ("no", "finalized", 1), ("", "disputed", 2))
        state, mod = self._state(dets)
        assert state == mod.UNDER_REVIEW
        # CONTROL: without the review the same captures contradict.
        assert self._state(dets[:2])[0] == mod.UNSTABLE

    @pytest.mark.parametrize(
        "kw",
        [{"fetch_error": "HTTP 503"}, {"attachment": "unverifiable"}],
        ids=["failed-fetch", "another-market"],
    )
    def test_control_a_review_that_is_not_this_markets_word_is_no_review(self, kw):
        dets = self._caps(("yes", "finalized", 0)) + self._caps(("", "disputed", 1), **kw)
        state, mod = self._state(dets)
        assert state == mod.AGREE

    @pytest.mark.parametrize(
        "kw",
        [{"fetch_error": "HTTP 503"}, {"attachment": "unverifiable"}, {"fetched_at": None}],
        ids=["failed-fetch", "another-market", "no-time"],
    )
    def test_a_finalized_capture_that_cannot_be_trusted_or_ordered_does_not_release(self, kw):
        dets = self._caps(("yes", "finalized", 0), ("", "disputed", 1))
        late = _det(self.C, "yes", fetched_at=self.T0 + timedelta(hours=2))
        dets.append({**late, **kw})
        state, mod = self._state(dets)
        assert state == mod.UNDER_REVIEW

    def test_a_review_of_unreadable_time_stays_under_review(self):
        dets = self._caps(("yes", "finalized", 5))
        dets.append(_det(self.C, "", venue_status="disputed", fetched_at=None))
        state, mod = self._state(dets)
        assert state == mod.UNDER_REVIEW

    def test_the_report_fails_naming_the_state_and_the_rows_reconcile(self):
        rows = [_row(self.C, True), _row("KXHIGHCHI-26SEP16-B77.5", False, prediction_id="p2")]
        dets = self._caps(("yes", "finalized", 0), ("", "disputed", 1))
        dets.append(_det("KXHIGHCHI-26SEP16-B77.5", "no"))
        mod, report = _evaluate(rows, dets)
        assert report.state_counts == {mod.UNDER_REVIEW: 1, mod.AGREE: 1}
        assert sum(report.state_counts.values()) == report.expected_rows == 2
        assert report.verdict == mod.FAIL
        assert any("venue_under_review" in r for r in report.reasons), report.reasons


class TestAReleasedReviewIsNotCertifiedOnItsPreReviewVerdict:
    """#2394 round 2 H1: finalized/determined YES -> review -> finalized '' read the OLD YES
    (``agree`` / ``inherited_from_venue``). The store reads it ``unreadable`` (step 3 of
    ``VenueVerdicts``' order); so does the check now, independently (ADR-031)."""

    C = "KXHIGHCHI-26SEP16-B75.5"
    T0 = NOW - timedelta(hours=6)

    def _cap(self, result, status, hours, **kw):
        return _det(
            self.C, result, venue_status=status, fetched_at=self.T0 + timedelta(hours=hours), **kw
        )

    def _classify(self, dets, settle_reason="forecast"):
        mod = _mod()
        return mod._classify(_row(self.C, True, settle_reason=settle_reason), dets)[0], mod

    @pytest.mark.parametrize("settle_reason", ["forecast", "venue_determination"])
    @pytest.mark.parametrize("review_result", ["", "yes"])
    @pytest.mark.parametrize("pre", ["finalized", "determined"])
    @pytest.mark.parametrize("released_by", ["", None])
    def test_released_by_a_finalized_capture_with_no_result_has_no_verdict(
        self, settle_reason, review_result, pre, released_by
    ):
        dets = [
            self._cap("yes", pre, 0),
            self._cap(review_result, "disputed", 1),
            self._cap(released_by, "finalized", 2),
        ]
        state, mod = self._classify(dets, settle_reason)
        # named apart from an unreadable verdict (round 3 R3-REG-1): R1 counts it uncovered
        assert state == mod.REVIEW_NO_VERDICT == "venue_review_released_no_verdict"
        assert mod.REVIEW_NO_VERDICT in mod._FAILING_STATES
        # CONTROL: released by a USABLE finalized YES, the row is certified again.
        dets[-1] = self._cap("yes", "finalized", 2)
        control, _ = self._classify(dets, settle_reason)
        assert control == (mod.AGREE if settle_reason == "forecast" else mod.INHERITED)

    def test_released_into_a_price_never_certifies_a_yes(self):
        """After B3 the store reads a scalar release as ``fractional`` (or a contradiction
        beside a pre-review YES). The check never certifies a binary YES there."""
        mod = _mod()
        yes_then_price = [
            self._cap("yes", "finalized", 0),
            self._cap("", "disputed", 1),
            self._cap("scalar", "finalized", 2),
        ]
        assert self._classify(yes_then_price)[0] == mod.UNSTABLE
        price_then_price = [
            self._cap("scalar", "finalized", 0),
            self._cap("", "disputed", 1),
            self._cap("scalar", "finalized", 2),
        ]
        assert self._classify(price_then_price)[0] == mod.UNREADABLE

    def test_a_later_determined_capture_does_not_release(self):
        """P1(a): the mutant that let a later ``determined`` capture release survived 632
        tests. CONTROL: the same timeline with a later ``finalized`` is released."""
        mod = _mod()
        dets = [
            self._cap("yes", "finalized", 0),
            self._cap("", "disputed", 1),
            self._cap("yes", "determined", 2),
        ]
        assert self._classify(dets)[0] == mod.UNDER_REVIEW
        dets[-1] = self._cap("yes", "finalized", 2)
        assert self._classify(dets)[0] == mod.AGREE

    def test_a_padded_status_is_not_a_review_as_in_the_store(self):
        """The store compares ``lower(d.venue_status)``, unstripped; so does the check."""
        mod = _mod()
        dets = [self._cap("yes", "finalized", 0), self._cap("", " disputed", 1)]
        assert self._classify(dets)[0] == mod.AGREE
        dets[-1] = self._cap("", "DISPUTED", 1)
        assert self._classify(dets)[0] == mod.UNDER_REVIEW

    @pytest.mark.parametrize(
        ("result", "status", "priced"),
        [
            ("scalar", "finalized", True),
            ("SCALAR", "FINALIZED", True),
            (" scalar", "finalized", False),
            ("scalar", "finalized ", False),
        ],
        ids=["CONTROL", "CONTROL-case-folded", "padded-result", "padded-status"],
    )
    def test_a_price_cell_reads_status_and_result_by_the_one_rule(self, result, status, priced):
        """Round 3 low: one rule for every status and result the check reads, the store's
        (``lower()``, unstripped): a padded ``scalar`` or ``finalized`` is no price cell
        there (``lower(d.venue_result) = 'scalar'``), so it is none here."""
        mod = _mod()
        dets = [_det(self.C, result, venue_status=status)]
        assert mod._finalized_scalar_contracts(dets) == ({self.C} if priced else set())


class TestTheOrphanCaveatNamesAMarketUnderReview:
    """#2394 round 2 low: a venue-settled market with no settled ledger row because the
    venue put it under review is pending by design. It is not a settler orphan, and a
    priced one is not a #2393 exclusion."""

    _reasons = staticmethod(TestTheOrphanCaveatCountsSettlerFailuresOnly._reasons)

    def _reviewed(self, ticker, result):
        return [
            _det(
                ticker, result, determination_id=f"{ticker}1", fetched_at=FRESH - timedelta(hours=1)
            ),
            _det(ticker, "", determination_id=f"{ticker}2", venue_status="disputed"),
        ]

    def test_a_reviewed_priced_cell_is_named_under_review_never_2393(self, monkeypatch, tmp_path):
        total, (caveat,) = self._reasons(
            monkeypatch, tmp_path, ["S", "O"], self._reviewed("S", "scalar")
        )
        assert total == 2 and caveat.startswith("CAVEAT: 1 market(s)")
        assert "1 market(s) under the venue's outcome review" in caveat
        assert "last-fair-price" not in caveat

    def test_a_reviewed_binary_orphan_alone_raises_no_caveat(self, monkeypatch, tmp_path):
        total, caveats = self._reasons(monkeypatch, tmp_path, ["R"], self._reviewed("R", "yes"))
        assert (total, caveats) == (1, [])


class TestTheOrphanQueryPlansSerially:
    """2026-10-16 on gmk: ``venue_determination`` crossed 3072 pages (24 MB) and the planner
    gave ``_VENUE_SETTLED_SQL`` a 2-worker Parallel Hash Left Join; leader + 2 workers at
    work_mem 9614kB x hash_mem_multiplier 2 outgrew the db container's 64 MB /dev/shm
    (``psycopg2.errors.DiskFull: could not resize shared memory segment``), so the check
    wrote no report and R1/weather FAILed. ``max_parallel_workers_per_gather`` 1 or 0
    passed, 2 failed.

    Every ``SibylDatabase.fetch_all_dicts`` call borrows a pooled connection and returns it
    with its transaction rolled back (``psycopg2.pool`` ``putconn``), so a SET issued as
    its own call would be reverted, or land on another connection, before the query ran.
    The SET therefore travels in the SAME execute as the query, ahead of it, and is
    ``LOCAL``: it ends with that transaction and never leaks into the pool."""

    @staticmethod
    def _statements_of_the_orphan_query() -> list[str]:
        mod = _mod()
        db = _FakeDb()
        mod._load(db, "weather", NOW - timedelta(hours=720))
        (orphan_sql,) = [q for q, _ in db.queries if "LEFT JOIN alpha_event_ledger" in q]
        return [" ".join(s.split()) for s in orphan_sql.split(";") if s.strip()]

    def test_the_parallel_off_set_runs_in_the_same_execute_before_the_query(self):
        statements = self._statements_of_the_orphan_query()
        assert statements[0] == "SET LOCAL max_parallel_workers_per_gather = 0", statements
        assert len(statements) == 2 and statements[1].startswith("SELECT DISTINCT"), statements

    def test_the_query_after_the_set_takes_exactly_the_two_parameters(self):
        (_, select) = self._statements_of_the_orphan_query()
        assert select.count("%s") == 2 and "%s" not in self._statements_of_the_orphan_query()[0]
