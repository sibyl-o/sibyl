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


def _row(contract_id, outcome, *, quarantined=False, prediction_id="p1"):
    return {
        "prediction_id": prediction_id,
        "contract_id": contract_id,
        "model_id": "weather_v1",
        "model_version": 1,
        "outcome": outcome,
        "settled_at": NOW - timedelta(hours=1),
        "settle_reason": "forecast",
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
):
    return {
        "determination_id": determination_id or f"{contract_id}:{venue_result}:{fetched_at}",
        "requested_ticker": contract_id,
        "venue_ticker": contract_id if venue_ticker is None else venue_ticker,
        "venue_result": venue_result,
        "venue_status": "finalized",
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
    """Real settler, real venue determinations, synthetic observation."""

    @staticmethod
    def _our_outcomes(monkeypatch):
        import sibyl.domains.weather.data.nws_fetcher as nws

        class _FakeFetcher:
            async def fetch_observation(self, city, target_date):
                return _Obs()

            async def close(self):
                return None

        # `_make_weather_settler` imports NWSFetcher inside the factory function,
        # so patching the module attribute before constructing the settler is what
        # reaches it. This drives the PRODUCTION settle path — the parser, the
        # city→station map, the direction convention — with nothing stubbed but
        # the weather observation itself.
        monkeypatch.setattr(nws, "NWSFetcher", _FakeFetcher)
        from sibyl.cli.factory import _make_weather_settler

        settler = _make_weather_settler()
        tickers = list(json.loads(_FIXTURE.read_text())["markets"])
        return {cid: bool(outcome) for cid, outcome, *_ in settler(set(tickers))}

    def test_the_real_settler_disagrees_with_the_real_venue_and_the_check_fails(self, monkeypatch):
        venue = {
            ticker: entry["market"]["result"]
            for ticker, entry in json.loads(_FIXTURE.read_text())["markets"].items()
        }
        ours = self._our_outcomes(monkeypatch)
        assert set(ours) == set(venue), "the settler resolved a different contract set"

        rows = [_row(cid, ours[cid], prediction_id=f"p-{cid}") for cid in sorted(ours)]
        dets = [_det(cid, venue[cid]) for cid in sorted(venue)]
        _, report = _evaluate(rows, dets)

        assert report.verdict == "FAIL"
        assert report.mismatches == 3
        assert report.agreements == 1
        mismatched = {e["contract_id"] for e in report.mismatch_examples}
        assert mismatched == {
            "KXHIGHCHI-26SEP16-T71",  # we read `T` as ">= 71"; the venue settles "< 71"
            "KXHIGHCHI-26SEP16-B75.5",  # we read `B75.5` as a bound; the venue's is [75, 76]
            "KXHIGHCHI-26SEP16-B77.5",
        }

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
            "newest capture",
        ):
            assert needle in text

    def test_to_dict_is_json_serialisable(self):
        _, report = _evaluate([_row("A", True)], [_det("A", "yes")])
        json.dumps(report.to_dict(), default=str)
