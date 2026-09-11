"""Tests for the observe-only ADR-021 measurement-health invariants.

Covers the pure invariant evaluation (each PASS/INFO/WARN/FAIL status) and the
DB-backed report against an in-memory fake ``alpha_event_ledger`` +
``model_performance_series`` — including the production-found silent defects:
re-emission bloat (settled_rows >> distinct contracts → WARN) and the
series↔ledger cardinality cross-check (series n EXCEEDS the distinct settled
predictions → FAIL, the real #1133 score-time-dedup regression guard).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.measurement_health import (
    MIN_OBSERVATIONS_TRUSTWORTHY,
    MIN_SETTLED_FOR_RATE,
    REEMISSION_RATIO_WARN,
    STALE_OPEN_FAIL_COUNT,
    InvariantCheck,
    MeasurementHealthReport,
    _build_bracket_coherence,
    evaluate_series_invariants,
    measurement_health,
)

_NOW = datetime.now(UTC)

#: Sentinel distinguishing "caller omitted the money column" (use the fixture
#: default) from an explicit ``None`` (model the un-costed production state).
_UNSET: Any = object()


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Pin the producer-liveness section to an EMPTY tmp data dir.

    ``measurement_health`` resolves its sleeve-history directory from
    ``$SIBYL_DATA_DIR`` → repo root, so without this a report's liveness verdict
    would depend on whether the checkout running the suite happens to carry live
    sleeves — green on a laptop, warn on gmk. Tests that mean to exercise
    liveness seed this directory themselves.
    """
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("SIBYL_DATA_DIR", str(d))
    return d


def _seed_live_producer(data_dir: Path, strategy: str = "csp_ladder") -> None:
    """A sleeve whose mark MOVED inside the window — a producer still producing."""
    today = datetime.now(UTC).date().isoformat()
    sleeves = data_dir / "sleeves"
    sleeves.mkdir(parents=True, exist_ok=True)
    (sleeves / f"history_{strategy}.jsonl").write_text(
        json.dumps({"date": "2026-01-05", "nav_cents": 1_000_000})
        + "\n"
        + json.dumps({"date": today, "nav_cents": 1_000_500})
        + "\n"
    )


# ── In-memory fake DB modelling the ledger + series + the three reads ────────


class FakeDb:
    """Models ``alpha_event_ledger`` (raw rows) + ``model_performance_series``
    (latest-point rows) and computes the three aggregate reads in Python,
    mirroring the SQL the module issues. Read-only."""

    def __init__(
        self,
        *,
        series_rows: list[dict[str, Any]] | None = None,
        ledger_rows: list[dict[str, Any]] | None = None,
        boom: bool = False,
    ) -> None:
        self._series = series_rows or []
        self._ledger = ledger_rows or []
        self._boom = boom

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        if self._boom:
            raise RuntimeError("simulated DB failure")
        if "FROM model_performance_series" in query:
            # DISTINCT ON (model, version, domain) ORDER BY computed_at DESC.
            latest: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
            for r in sorted(self._series, key=lambda x: x["computed_at"]):
                latest[(r["model_id"], r["model_version"], r["domain"])] = r
            return list(latest.values())
        if "n_incomplete_events" in query:
            groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for r in self._ledger:
                if r.get("is_backtest"):
                    continue
                if r["domain"] == "weather" and r.get("record_only"):
                    continue  # PR #2014: weather observation rows are not gate population
                et = r.get("event_ticker")
                if et is None:
                    continue
                groups.setdefault((r["domain"], et), []).append(r)
            counts: dict[str, int] = {}
            for (dom, _et), rows in groups.items():
                n_settled = sum(1 for x in rows if x.get("settled_at") is not None)
                n_open = sum(1 for x in rows if x.get("settled_at") is None)
                if n_settled > 0 and n_open > 0:
                    counts[dom] = counts.get(dom, 0) + 1
            return [{"domain": d, "n_incomplete_events": c} for d, c in counts.items()]
        if "aged_open" in query:  # per-domain stale-open (default or class-override CASE)
            assert params is not None
            # Two shapes, mirroring ``_stale_open_query``: (cutoff, domain) for
            # plain domains; (pat1, cut1, …, default_cutoff, domain) for
            # ``STALE_OPEN_CLASS_OVERRIDES`` domains (per-row CASE cutoff).
            domain = params[-1]
            if len(params) == 2:
                overrides: list[tuple[str, Any]] = []
                default_cutoff = params[0]
            else:
                default_cutoff = params[-2]
                overrides = [(params[i], params[i + 1]) for i in range(0, len(params) - 2, 2)]

            def _cutoff_for(cid: Any) -> Any:
                for pat, cut in overrides:
                    if re.fullmatch(str(pat).replace("%", ".*"), str(cid or "")):
                        return cut
                return default_cutoff

            stale_by_key: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
            for r in self._ledger:
                if r.get("is_backtest") or r["domain"] != domain:
                    continue
                stale_by_key.setdefault(
                    (r["model_id"], r["model_version"], r["domain"]), []
                ).append(r)
            stale_out: list[dict[str, Any]] = []
            for (mid, mver, dom), rows in stale_by_key.items():
                opened = [x for x in rows if x.get("settled_at") is None]
                aged = [
                    x
                    for x in opened
                    if x.get("predicted_at") is not None
                    and x["predicted_at"] < _cutoff_for(x.get("contract_id"))
                ]
                oldest = min(
                    (x["predicted_at"] for x in opened if x.get("predicted_at") is not None),
                    default=None,
                )
                stale_out.append(
                    {
                        "model_id": mid,
                        "model_version": mver,
                        "domain": dom,
                        "open_rows": len(opened),
                        "aged_open": len(aged),
                        "oldest_open": oldest,
                    }
                )
            return stale_out
        if "n_costed" in query:  # per-(model,version,domain) cost-accounting coverage
            from sibyl.monitoring.measurement_health import FORECAST_SETTLE_REASONS

            cost_by_key: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
            for r in self._ledger:
                if r.get("is_backtest") or r.get("quarantined"):
                    continue
                if r.get("settled_at") is None or r.get("gross_pnl_cents") is None:
                    continue
                if r.get("record_only"):
                    continue
                if (r.get("settle_reason") or "") in FORECAST_SETTLE_REASONS:
                    continue
                cost_by_key.setdefault((r["model_id"], r["model_version"], r["domain"]), []).append(
                    r
                )
            cost_out: list[dict[str, Any]] = []
            for (mid, mver, dom), rows in cost_by_key.items():
                costed = [x for x in rows if x.get("cost_cents") is not None]
                cost_out.append(
                    {
                        "model_id": mid,
                        "model_version": mver,
                        "domain": dom,
                        "n_executed": len(rows),
                        "n_costed": len(costed),
                        "n_cost_negative": sum(1 for x in costed if x["cost_cents"] < 0),
                        "n_cost_inconsistent": sum(
                            1
                            for x in costed
                            if x.get("realized_pnl_cents")
                            != (x["gross_pnl_cents"] - x["cost_cents"])
                        ),
                    }
                )
            return cost_out
        if "FROM alpha_event_ledger" in query:  # per-(model,version,domain) ledger health
            by_key: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
            for r in self._ledger:
                if r.get("is_backtest"):
                    continue
                by_key.setdefault((r["model_id"], r["model_version"], r["domain"]), []).append(r)
            out: list[dict[str, Any]] = []
            for (mid, mver, dom), rows in by_key.items():
                settled = [x for x in rows if x.get("settled_at") is not None]
                opened = [x for x in rows if x.get("settled_at") is None]
                distinct = len({x["contract_id"] for x in settled})
                distinct_events = len(
                    {x["event_ticker"] for x in settled if x.get("event_ticker") is not None}
                )
                out.append(
                    {
                        "model_id": mid,
                        "model_version": mver,
                        "domain": dom,
                        "total_rows": len(rows),
                        "settled_rows": len(settled),
                        "open_rows": len(opened),
                        "distinct_contracts": distinct,
                        "distinct_events": distinct_events,
                    }
                )
            return out
        raise AssertionError(f"unexpected query: {query}")


def _series_row(
    *,
    model_id: str,
    model_version: int,
    domain: str,
    metric_kind: str,
    n: int,
    computed_at: datetime,
    low_sample: bool = False,
    **metrics: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "model_id": model_id,
        "model_version": model_version,
        "domain": domain,
        "metric_kind": metric_kind,
        "n_observations": n,
        "n_events": None,
        "rank_ic": None,
        "brier": None,
        "rps": None,
        "rank_ic_ci_low": None,
        "rank_ic_ci_high": None,
        "brier_ci_low": None,
        "brier_ci_high": None,
        "rps_ci_low": None,
        "rps_ci_high": None,
        "low_sample": low_sample,
        "computed_at": computed_at,
    }
    row.update(metrics)
    return row


def _ledger_row(
    *,
    domain: str,
    contract_id: str,
    model_id: str | None = "m",
    model_version: int | None = 1,
    settled: bool = True,
    event_ticker: str | None = None,
    predicted_at: datetime | None = None,
    gross_pnl_cents: int | None = _UNSET,
    cost_cents: int | None = _UNSET,
    realized_pnl_cents: int | None = _UNSET,
    settle_reason: str | None = None,
    record_only: bool = False,
) -> dict[str, Any]:
    # Money defaults model a fully-costed, internally-consistent EXECUTED settle
    # (realized = gross - cost) so the pre-existing fixtures keep their meaning.
    # Pass an explicit ``cost_cents=None`` to model the live production state
    # (un-costed → the gross-vs-net invariant cannot run), or a mismatched
    # ``realized_pnl_cents`` to model a genuinely BROKEN net accounting.
    if settled:
        gross = 100 if gross_pnl_cents is _UNSET else gross_pnl_cents
        cost = 2 if cost_cents is _UNSET else cost_cents
        if realized_pnl_cents is _UNSET:
            realized = gross if (gross is None or cost is None) else gross - cost
        else:
            realized = realized_pnl_cents
    else:
        gross = cost = realized = None
    return {
        "domain": domain,
        "contract_id": contract_id,
        "model_id": model_id,
        "model_version": model_version,
        "settled_at": _NOW if settled else None,
        "event_ticker": event_ticker,
        # predicted_at defaults to NOW (a fresh in-flight row); pass an OLD value
        # to model a stale-open prediction that never settled.
        "predicted_at": predicted_at if predicted_at is not None else _NOW,
        "is_backtest": False,
        "quarantined": False,
        "gross_pnl_cents": gross,
        "cost_cents": cost,
        "realized_pnl_cents": realized,
        "settle_reason": settle_reason,
        "record_only": record_only,
    }


# ── Pure invariant evaluation ────────────────────────────────────────────────


def _eval(**over: Any) -> tuple[list[InvariantCheck], float | None]:
    base: dict[str, Any] = dict(
        domain="nfl",
        n=50,
        low_sample=False,
        staleness_hours=1.0,
        settled_rows=50,
        open_rows=5,
        total_rows=55,
        distinct_contracts=50,
        expected_distinct=50,
        cardinality_unit="contracts",
        n_incomplete_events=0,
        aged_open=0,
        oldest_open_age_hours=None,
        n_executed_settled=50,
        n_costed=50,
        n_cost_inconsistent=0,
        n_cost_negative=0,
    )
    base.update(over)
    return evaluate_series_invariants(**base)


def _status(checks: list[InvariantCheck], name: str) -> str:
    return next(c.status for c in checks if c.name == name)


def test_all_pass_healthy_series() -> None:
    checks, ratio = _eval()
    assert ratio == 1.0
    for name in (
        "reemission",
        "cardinality",
        "accounting",
        "cost_accounting",
        "freshness",
        "maturity",
    ):
        assert _status(checks, name) == "pass", name


def test_reemission_warn_when_bloated() -> None:
    # 85 settled rows for 1 contract (the crypto-bracket #1133 class).
    checks, ratio = _eval(settled_rows=85, distinct_contracts=1)
    assert ratio is not None and ratio >= REEMISSION_RATIO_WARN
    assert _status(checks, "reemission") == "warn"


def test_cardinality_fail_when_series_n_exceeds_distinct() -> None:
    # series n=50 but only 10 distinct settled predictions exist → the score-time
    # dedup (#1133) regressed (re-emissions re-counted as independent obs) → FAIL.
    checks, _ = _eval(n=50, expected_distinct=10)
    assert _status(checks, "cardinality") == "fail"


def test_cardinality_pass_within_distinct() -> None:
    # series n=50 <= 50 distinct (one obs per prediction) → PASS.
    checks, _ = _eval(n=50, expected_distinct=50)
    assert _status(checks, "cardinality") == "pass"


def test_cardinality_slack_absorbs_settle_read_race() -> None:
    # n exactly one over distinct is within the race slack → still PASS.
    checks, _ = _eval(n=51, expected_distinct=50)
    assert _status(checks, "cardinality") == "pass"
    # two over trips the FAIL.
    checks2, _ = _eval(n=52, expected_distinct=50)
    assert _status(checks2, "cardinality") == "fail"


def test_accounting_fail_on_mismatch() -> None:
    checks, _ = _eval(settled_rows=50, open_rows=5, total_rows=999)
    assert _status(checks, "accounting") == "fail"


def test_accounting_fail_on_negative() -> None:
    checks, _ = _eval(settled_rows=-1, open_rows=5, total_rows=4)
    assert _status(checks, "accounting") == "fail"


# ── cost accounting: the gross-vs-net invariant must be FALSIFIABLE ──────────
#
# Audit 2026-08-01 theme T8: the derived net-accounting check
# (``realized IS DISTINCT FROM gross - cost``) returned 0 broken rows on all
# 1,127,392 settled rows because its precondition (``cost_cents IS NOT NULL``)
# never holds — a green check that CANNOT go red. These tests pin the three
# states apart: costed+consistent (pass), costed+INCONSISTENT (fail, i.e. the
# check can now fail), and cost ABSENT (warn/info — explicitly NOT pass).


def test_cost_accounting_pass_when_fully_costed_and_consistent() -> None:
    # (a) cost present + realized == gross - cost on every executed row.
    checks, _ = _eval(n_executed_settled=50, n_costed=50, n_cost_inconsistent=0)
    assert _status(checks, "cost_accounting") == "pass"


def test_cost_accounting_fail_when_costed_but_inconsistent() -> None:
    # (b) THE FALSIFIABILITY TEST: cost is present and the accounting is broken.
    # Before this check existed the identical population read PASS.
    checks, _ = _eval(n_executed_settled=50, n_costed=50, n_cost_inconsistent=3)
    assert _status(checks, "cost_accounting") == "fail"
    msg = next(c.message for c in checks if c.name == "cost_accounting")
    assert "3" in msg


def test_cost_accounting_fail_on_negative_cost() -> None:
    # A fee is a DEBIT — a negative cost_cents would silently INFLATE net P&L.
    checks, _ = _eval(n_executed_settled=50, n_costed=50, n_cost_negative=1)
    assert _status(checks, "cost_accounting") == "fail"


def test_cost_accounting_uncosted_executed_cohort_is_not_pass() -> None:
    # (c) the LIVE production state: executed rows exist, none carry a cost →
    # realized == gross by construction and the invariant is VACUOUS. Must NOT
    # read pass — an un-run check laundered as green is the defect itself.
    checks, _ = _eval(n_executed_settled=50, n_costed=0)
    status = _status(checks, "cost_accounting")
    assert status != "pass"
    assert status == "warn"
    msg = next(c.message for c in checks if c.name == "cost_accounting")
    assert "vacuous" in msg.lower()


def test_cost_accounting_warn_on_partial_coverage() -> None:
    # A producer that costs only SOME executed rows makes the net metric a
    # non-random subset — visible, not silently averaged.
    checks, _ = _eval(n_executed_settled=50, n_costed=10)
    assert _status(checks, "cost_accounting") == "warn"
    msg = next(c.message for c in checks if c.name == "cost_accounting")
    assert "10" in msg and "50" in msg


def test_cost_accounting_not_applicable_when_no_executed_rows() -> None:
    # (c') a forecast-only series (post-P1b crypto/weather/sports) never traded,
    # so there is no fee to measure. INFO — honestly "not applicable", not pass.
    checks, _ = _eval(n_executed_settled=0, n_costed=0)
    status = _status(checks, "cost_accounting")
    assert status == "info"
    assert status != "pass"


def test_cost_accounting_inconsistency_outranks_missing_coverage() -> None:
    # Partial coverage AND a broken row → the FAIL wins (the worse verdict).
    checks, _ = _eval(n_executed_settled=50, n_costed=10, n_cost_inconsistent=1)
    assert _status(checks, "cost_accounting") == "fail"


def test_freshness_warn_when_stale() -> None:
    # nfl cadence is generous (21d); 60 days old must amber.
    checks, _ = _eval(staleness_hours=24 * 60)
    assert _status(checks, "freshness") == "warn"


def test_freshness_info_when_no_timestamp() -> None:
    checks, _ = _eval(staleness_hours=None)
    assert _status(checks, "freshness") == "info"


def test_maturity_info_when_low_n() -> None:
    checks, _ = _eval(n=MIN_OBSERVATIONS_TRUSTWORTHY - 1)
    assert _status(checks, "maturity") == "info"


def test_maturity_info_when_low_sample_flag() -> None:
    checks, _ = _eval(low_sample=True)
    assert _status(checks, "maturity") == "info"


def test_incomplete_partition_info_for_scalar_domain() -> None:
    checks, _ = _eval(domain="crypto", n_incomplete_events=4)
    assert _status(checks, "incomplete_partitions") == "info"


def test_incomplete_partition_not_emitted_for_binary_domain() -> None:
    checks, _ = _eval(domain="nfl", n_incomplete_events=4)
    assert all(c.name != "incomplete_partitions" for c in checks)


def test_stale_open_pass_when_none_aged() -> None:
    checks, _ = _eval(aged_open=0)
    assert _status(checks, "stale_open") == "pass"


def test_stale_open_warn_when_a_few_aged() -> None:
    # A small count → WARN (possible benign voids), never FAIL on a single row.
    checks, _ = _eval(aged_open=1, oldest_open_age_hours=24 * 9, settled_rows=200)
    assert _status(checks, "stale_open") == "warn"


def test_stale_open_fail_when_large_absolute_count() -> None:
    # > STALE_OPEN_FAIL_COUNT aged-open rows → FAIL (settlement-stream drop).
    checks, _ = _eval(aged_open=STALE_OPEN_FAIL_COUNT + 1, settled_rows=10_000)
    assert _status(checks, "stale_open") == "fail"


def test_stale_open_fail_when_high_rate() -> None:
    # Below the absolute count but > 5% of the domain's settled count → FAIL.
    # settled_rows == MIN_SETTLED_FOR_RATE so the RATE rule is in force.
    checks, _ = _eval(aged_open=5, settled_rows=MIN_SETTLED_FOR_RATE)  # 25% > 5%
    assert _status(checks, "stale_open") == "fail"


def test_stale_open_rate_floored_for_tiny_denominator() -> None:
    # The honest-not-alarmist contract: on a brand-new low-volume series the RATE
    # rule is SUPPRESSED below MIN_SETTLED_FOR_RATE, so a benign void can't FAIL.
    # 2 aged-open vs 15 settled is 13% (> 5%), but 15 < the floor → WARN, not FAIL
    # (only the absolute > STALE_OPEN_FAIL_COUNT rule can escalate this series).
    checks, _ = _eval(aged_open=2, settled_rows=MIN_SETTLED_FOR_RATE - 5)
    assert _status(checks, "stale_open") == "warn"


# ── DB-backed report ─────────────────────────────────────────────────────────


def test_report_healthy_series_overall_pass(isolated_data_dir: Path) -> None:
    # An honest green attests BOTH halves: rows accrued AND the producer that
    # writes them is still producing. Without the live sleeve this report is
    # INFO — a liveness section that was never evaluated cannot read pass.
    _seed_live_producer(isolated_data_dir)
    series = [
        _series_row(
            model_id="nfl_v3",
            model_version=3,
            domain="nfl",
            metric_kind="brier",
            n=50,
            computed_at=_NOW,
            brier=0.2,
            brier_ci_low=0.18,
            brier_ci_high=0.22,
        )
    ]
    # Ledger rows carry the SAME model identity as the series (in production the
    # series (model,version) is DERIVED from the ledger rows, so they always join).
    ledger = [
        _ledger_row(domain="nfl", contract_id=f"C{i}", model_id="nfl_v3", model_version=3)
        for i in range(50)
    ]
    ledger += [
        _ledger_row(
            domain="nfl", contract_id=f"O{i}", model_id="nfl_v3", model_version=3, settled=False
        )
        for i in range(5)
    ]
    report = measurement_health(FakeDb(series_rows=series, ledger_rows=ledger))
    assert isinstance(report, MeasurementHealthReport)
    assert report.status == "pass"
    assert report.degraded is False
    s = report.series[0]
    assert s.metric_kind == "brier"
    assert s.metric_value == 0.2
    assert s.n == 50
    assert s.reemission_ratio == 1.0
    assert s.distinct_events == 0  # nfl rows carry no event_ticker
    # n (50) <= distinct_contracts (50) → cardinality PASS (dedup intact).
    assert next(c for c in s.checks if c.name == "cardinality").status == "pass"
    assert next(c for c in s.checks if c.name == "cost_accounting").status == "pass"
    assert s.n_executed_settled == 50
    assert s.n_costed == 50
    assert [p.status for p in report.producer_liveness] == ["pass"]


def _cost_report(**row_over: Any) -> MeasurementHealthReport:
    """One nfl series + 50 settled ledger rows shaped by ``row_over``."""
    series = [
        _series_row(
            model_id="nfl_v3",
            model_version=3,
            domain="nfl",
            metric_kind="brier",
            n=50,
            computed_at=_NOW,
            brier=0.2,
            brier_ci_low=0.18,
            brier_ci_high=0.22,
        )
    ]
    ledger = [
        _ledger_row(
            domain="nfl",
            contract_id=f"C{i}",
            model_id="nfl_v3",
            model_version=3,
            **row_over,
        )
        for i in range(50)
    ]
    return measurement_health(FakeDb(series_rows=series, ledger_rows=ledger))


def test_report_cost_accounting_goes_red_end_to_end() -> None:
    """The whole point: this invariant CAN report a failure.

    Costed rows whose ``realized_pnl_cents`` does not equal ``gross - cost``
    turn the check — and the whole report — red. The pre-existing shape of this
    query returned 0 broken rows and read PASS forever.
    """
    report = _cost_report(gross_pnl_cents=100, cost_cents=2, realized_pnl_cents=100)
    s = report.series[0]
    check = next(c for c in s.checks if c.name == "cost_accounting")
    assert check.status == "fail"
    assert s.n_cost_inconsistent == 50
    assert report.status == "fail"


def test_report_uncosted_executed_cohort_is_not_pass() -> None:
    """The LIVE state (all 1.1M settled rows carry cost_cents IS NULL).

    The identical fixture reads ``pass`` under the old check set; under the new
    one it is amber with an explicit "the invariant did not run" message.
    """
    report = _cost_report(cost_cents=None)
    s = report.series[0]
    check = next(c for c in s.checks if c.name == "cost_accounting")
    assert check.status == "warn"
    assert report.status != "pass"
    assert s.n_executed_settled == 50
    assert s.n_costed == 0
    assert "vacuous" in check.message.lower()


def test_report_forecast_rows_are_not_an_executed_cohort() -> None:
    """``mark_settled_forecasts`` writes gross=0/cost=NULL on never-traded rows.

    Those are NOT an un-costed executed cohort — there was no trade and so no
    fee. They must fall out of the executed denominator entirely, or every
    forecast-only domain would amber forever for a cost that was never incurred.
    """
    report = _cost_report(gross_pnl_cents=0, cost_cents=None, settle_reason="forecast")
    s = report.series[0]
    check = next(c for c in s.checks if c.name == "cost_accounting")
    assert check.status == "info"
    assert s.n_executed_settled == 0


def test_report_record_only_rows_are_not_an_executed_cohort() -> None:
    # record_only rows are quantity=0 ladder-completion forecasts — never traded.
    report = _cost_report(gross_pnl_cents=0, cost_cents=None, record_only=True)
    s = report.series[0]
    assert next(c for c in s.checks if c.name == "cost_accounting").status == "info"
    assert s.n_executed_settled == 0


def test_report_reconciler_rows_are_not_an_executed_cohort() -> None:
    # The M5 reconciler back-fills aged-open FORECAST rows (pnl/cost zeroed).
    report = _cost_report(gross_pnl_cents=0, cost_cents=None, settle_reason="reconciler_cache")
    s = report.series[0]
    assert next(c for c in s.checks if c.name == "cost_accounting").status == "info"
    assert s.n_executed_settled == 0


def test_report_reemission_present_warn() -> None:
    series = [
        _series_row(
            model_id="crypto_v16b",
            model_version=0,
            domain="crypto",
            metric_kind="rps",
            n=2,
            computed_at=_NOW,
            n_events=2,  # 2 distinct settled events (E1, E2) — matches the ledger
            rps=0.3,
            rps_ci_low=0.25,
            rps_ci_high=0.35,
        )
    ]
    # 85 settled rows for ONE bracket contract (event E1) — the re-emission bloat
    # class — plus event E2. All for crypto_v16b so they join the series.
    ledger = [
        _ledger_row(
            domain="crypto",
            contract_id="C1",
            event_ticker="E1",
            model_id="crypto_v16b",
            model_version=0,
        )
        for _ in range(85)
    ]
    # An incomplete partition: 1 settled + 1 open leg of event E2.
    ledger += [
        _ledger_row(
            domain="crypto",
            contract_id="C2",
            event_ticker="E2",
            model_id="crypto_v16b",
            model_version=0,
        ),
        _ledger_row(
            domain="crypto",
            contract_id="C3",
            event_ticker="E2",
            settled=False,
            model_id="crypto_v16b",
            model_version=0,
        ),
    ]
    report = measurement_health(FakeDb(series_rows=series, ledger_rows=ledger))
    s = report.series[0]
    assert s.reemission_ratio is not None and s.reemission_ratio >= REEMISSION_RATIO_WARN
    assert s.metric_kind == "rps"
    assert s.metric_value == 0.3
    assert s.n == 2  # n_events, not the 86 bracket rows
    assert s.n_incomplete_events == 1
    # n_events (2) <= distinct settled events (E1,E2 = 2) → cardinality PASS.
    assert next(c for c in s.checks if c.name == "cardinality").status == "pass"
    reemit = next(c for c in s.checks if c.name == "reemission")
    assert reemit.status == "warn"
    # n_events=10 < trustworthy floor → maturity INFO; WARN dominates overall.
    assert report.status == "warn"


def test_report_cardinality_fail_on_dedup_regression() -> None:
    # The series claims n=40 for (mlb_v2, 2, mlb), but the ledger has only 10
    # distinct settled contracts for that model — i.e. the score-time dedup (#1133)
    # regressed and re-emissions are being counted as independent observations.
    series = [
        _series_row(
            model_id="mlb_v2",
            model_version=2,
            domain="mlb",
            metric_kind="brier",
            n=40,
            computed_at=_NOW,
            brier=0.24,
        )
    ]
    # 10 distinct contracts, but each re-emitted 4x → 40 settled rows for (mlb_v2,2).
    ledger = [
        _ledger_row(domain="mlb", contract_id=f"C{i}", model_id="mlb_v2", model_version=2)
        for i in range(10)
        for _ in range(4)
    ]
    report = measurement_health(FakeDb(series_rows=series, ledger_rows=ledger))
    s = report.series[0]
    assert s.distinct_contracts == 10
    card = next(c for c in s.checks if c.name == "cardinality")
    assert card.status == "fail"  # n=40 > 10 distinct → dedup regression
    assert report.status == "fail"


def test_report_stale_open_per_domain_threshold() -> None:
    # Proves the per-domain window: a 10-day-old OPEN row is in-flight for crypto
    # (21d window → PASS) but aged for mlb (48h window → WARN). Same ledger age,
    # different verdict — the per-domain threshold is what distinguishes them.
    ten_days_ago = _NOW - timedelta(days=10)
    series = [
        _series_row(
            model_id="crypto_v16b",
            model_version=0,
            domain="crypto",
            metric_kind="brier",
            n=50,
            computed_at=_NOW,
            brier=0.2,
        ),
        _series_row(
            model_id="mlb_v2",
            model_version=2,
            domain="mlb",
            metric_kind="brier",
            n=50,
            computed_at=_NOW,
            brier=0.2,
        ),
    ]
    ledger: list[dict[str, Any]] = []
    for i in range(50):  # fresh settled rows in both domains
        ledger.append(
            _ledger_row(
                domain="crypto", contract_id=f"CC{i}", model_id="crypto_v16b", model_version=0
            )
        )
        ledger.append(
            _ledger_row(domain="mlb", contract_id=f"MC{i}", model_id="mlb_v2", model_version=2)
        )
    # One OPEN row per domain, predicted 10 days ago and never settled.
    ledger.append(
        _ledger_row(
            domain="crypto",
            contract_id="CO",
            model_id="crypto_v16b",
            model_version=0,
            settled=False,
            predicted_at=ten_days_ago,
        )
    )
    ledger.append(
        _ledger_row(
            domain="mlb",
            contract_id="MO",
            model_id="mlb_v2",
            model_version=2,
            settled=False,
            predicted_at=ten_days_ago,
        )
    )
    report = measurement_health(FakeDb(series_rows=series, ledger_rows=ledger))
    by_dom = {s.domain: s for s in report.series}
    crypto, mlb = by_dom["crypto"], by_dom["mlb"]
    # crypto 21d window: a 10d-old open row is still in-flight → PASS, aged_open 0.
    assert crypto.aged_open == 0
    assert next(c for c in crypto.checks if c.name == "stale_open").status == "pass"
    # mlb 48h window: a 10d-old open row is aged → WARN, aged_open 1 (oldest ~10d).
    assert mlb.aged_open == 1
    assert mlb.oldest_open_age_hours is not None and mlb.oldest_open_age_hours > 24 * 9
    assert next(c for c in mlb.checks if c.name == "stale_open").status == "warn"


def test_report_unscored_ledger_domain_surfaced() -> None:
    # economics has settled ledger rows but NO series → surfaced as unscored.
    ledger = [_ledger_row(domain="economics", contract_id=f"E{i}") for i in range(7)]
    report = measurement_health(FakeDb(series_rows=[], ledger_rows=ledger))
    assert len(report.unscored_ledger_domains) == 1
    u = report.unscored_ledger_domains[0]
    assert u.domain == "economics"
    assert u.settled_rows == 7


def test_coverage_records_but_never_settles_warns_when_aged() -> None:
    # Blind-spot fix: a domain that RECORDS but never settles has no series row AND
    # no settled rows, so it falls through both the series loop and the unscored
    # check. With open rows aged past the resolution window it must WARN (the crypto
    # 547-recorded / 0-settled starvation, finally made visible).
    old = _NOW - timedelta(days=30)
    ledger = [
        _ledger_row(domain="crypto", contract_id=f"KXBTC-{i}", settled=False, predicted_at=old)
        for i in range(5)
    ]
    report = measurement_health(FakeDb(series_rows=[], ledger_rows=ledger))
    cov = {c.domain: c for c in report.coverage}
    assert "crypto" in cov  # previously invisible to the report
    c = cov["crypto"]
    assert (c.recorded, c.settled, c.scored) == (5, 0, False)
    assert c.aged_open == 5 and c.status == "warn" and c.settlement_rate == 0.0
    assert report.status == "warn"  # folds into the overall report status


def test_coverage_in_flight_recorded_is_info_not_warn() -> None:
    # Fresh recorded-but-unsettled predictions (no event resolved yet) must NOT
    # false-alarm — INFO, not WARN. (crypto's Jul-01 brackets, mid-flight.)
    ledger = [
        _ledger_row(domain="crypto", contract_id=f"KXBTC-{i}", settled=False) for i in range(5)
    ]
    report = measurement_health(FakeDb(series_rows=[], ledger_rows=ledger))
    c = {x.domain: x for x in report.coverage}["crypto"]
    assert (c.recorded, c.settled, c.aged_open) == (5, 0, 0)
    assert c.status == "info"


def test_coverage_settled_but_unscored_is_info() -> None:
    # Settled rows but no series (scored by another path / brand-new domain) → INFO,
    # and still surfaced as an UnscoredDomain.
    ledger = [_ledger_row(domain="equities", contract_id=f"e{i}") for i in range(4)]
    report = measurement_health(FakeDb(series_rows=[], ledger_rows=ledger))
    c = {x.domain: x for x in report.coverage}["equities"]
    assert (c.settled, c.scored, c.status) == (4, False, "info")
    assert c.settlement_rate == 1.0


def test_coverage_scored_domain_is_pass() -> None:
    # A domain with a series row is scored → coverage PASS, settlement_rate computed.
    series = [
        _series_row(
            model_id="m",
            model_version=1,
            domain="mlb",
            metric_kind="brier",
            n=30,
            computed_at=_NOW,
            brier=0.2,
        )
    ]
    ledger = [_ledger_row(domain="mlb", contract_id=f"g{i}", settled=True) for i in range(30)]
    report = measurement_health(FakeDb(series_rows=series, ledger_rows=ledger))
    c = {x.domain: x for x in report.coverage}["mlb"]
    assert c.scored is True and c.status == "pass"
    assert (c.recorded, c.settled, c.settlement_rate) == (30, 30, 1.0)


def test_report_fail_soft_on_db_error() -> None:
    report = measurement_health(FakeDb(boom=True))
    assert report.degraded is True
    assert report.errors
    assert report.series == []
    # Never raises, never a hard status.
    assert report.status in {"info", "pass"}


def test_report_degraded_when_no_db(monkeypatch) -> None:
    monkeypatch.setattr("sibyl.monitoring.measurement_health._get_db", lambda: None)
    report = measurement_health(None)
    assert report.degraded is True
    assert report.status == "info"
    assert report.series == []


# ── ADR-021 #21: scalar-bracket emission coherence (Σp≈1 tripwire) ───────────


def _coh_rows(domain: str, sums: list[float]) -> list[dict]:
    """One per-event Σp row per entry (n_legs>=2 already implied by the SELECT)."""
    return [
        {"domain": domain, "event_ticker": f"{domain}-EV{i}", "sum_p": s, "n_legs": 6}
        for i, s in enumerate(sums)
    ]


def test_bracket_coherence_pass_when_partitions_sum_to_one() -> None:
    out = _build_bracket_coherence(_coh_rows("crypto", [0.99, 1.02, 0.97]))
    crypto = next(c for c in out if c.domain == "crypto")
    assert crypto.status == "pass"
    assert crypto.n_partition_events == 3 and crypto.n_incoherent == 0


def test_bracket_coherence_fail_on_systemic_incoherence() -> None:
    # The live defect: every event's recorded probs sum far above 1 (Σp up to ~21).
    out = _build_bracket_coherence(_coh_rows("crypto", [4.7, 21.2, 8.9, 12.0, 5.9]))
    crypto = next(c for c in out if c.domain == "crypto")
    assert crypto.status == "fail"  # >50% incoherent → systemic
    assert crypto.n_incoherent == 5
    assert crypto.worst_sum_p == 21.2
    assert "untrustworthy" in crypto.note


def test_bracket_coherence_warn_when_minority_incoherent() -> None:
    out = _build_bracket_coherence(_coh_rows("crypto", [1.0, 0.98, 1.01, 0.99, 3.4]))
    crypto = next(c for c in out if c.domain == "crypto")
    assert crypto.status == "warn"  # 1/5 incoherent → not yet systemic
    assert crypto.n_incoherent == 1


def test_bracket_coherence_pass_when_no_partition_events() -> None:
    # No crypto stream → no incoherence → PASS (must not degrade an otherwise-healthy
    # rollup to info just because crypto recorded nothing).
    out = _build_bracket_coherence([])
    crypto = next(c for c in out if c.domain == "crypto")
    assert crypto.status == "pass" and crypto.n_partition_events == 0


def test_bracket_coherence_ignores_non_partition_domains() -> None:
    # nfl is binary (not a scalar-bracket partition) — never coherence-judged, even
    # with rows that would look incoherent.
    out = _build_bracket_coherence(_coh_rows("nfl", [1.9, 1.9]))
    assert all(c.domain != "nfl" for c in out)


def test_cardinality_na_for_non_ledger_series() -> None:
    # A non-ledger-backed series (expected_distinct=None) must NOT run the
    # n>distinct comparison — it emits INFO, never FAIL. This is the
    # evaluate_series_invariants side of the equities composite_rank_ic fix.
    checks, _ = _eval(n=298, expected_distinct=None, cardinality_unit="n/a")
    assert _status(checks, "cardinality") == "info"


def test_report_composite_rank_ic_no_spurious_fail() -> None:
    # The 2026-07-13 misfire: equities composite_rank_ic is dual-written straight
    # into model_performance_series (festina-sourced), so alpha_event_ledger holds
    # ZERO equities rows. The ledger cardinality cross-check (series n=298 universe
    # names vs 0 ledger contracts) MUST NOT fire — it painted Pulse/Live/Risk red.
    series = [
        _series_row(
            model_id="equities_v7",
            model_version=7,
            domain="equities",
            metric_kind="composite_rank_ic",
            n=298,
            computed_at=_NOW,
            rank_ic=0.12,
        )
    ]
    report = measurement_health(FakeDb(series_rows=series, ledger_rows=[]))
    s = report.series[0]
    assert s.distinct_contracts == 0
    card = next(c for c in s.checks if c.name == "cardinality")
    assert card.status == "info"  # N/A, NOT a spurious fail
    # the whole report must not go red on this non-ledger series alone
    assert report.status != "fail"


def test_report_crps_uses_event_denominator() -> None:
    # crps (weather) IS ledger-backed but the unit is EVENTS, not contracts.
    # A weather crps series n=13 with 13 distinct settled events → PASS (not a
    # FAIL from cross-checking against distinct_contracts).
    series = [
        _series_row(
            model_id="weather_v2",
            model_version=2,
            domain="weather",
            metric_kind="crps",
            n=13,
            computed_at=_NOW,
            crps=2.4,
        )
    ]
    # 13 distinct events (each with several settled legs sharing an event_ticker).
    ledger = [
        _ledger_row(
            domain="weather",
            contract_id=f"KXHIGHDEN-{i}-T{80 + j}",
            model_id="weather_v2",
            model_version=2,
            event_ticker=f"WX:DAILY_HIGH:2026-07-{i:02d}:DEN",
        )
        for i in range(1, 14)
        for j in range(3)
    ]
    report = measurement_health(FakeDb(series_rows=series, ledger_rows=ledger))
    s = report.series[0]
    card = next(c for c in s.checks if c.name == "cardinality")
    assert card.status == "pass"  # 13 series obs <= 13 distinct events


def test_bracket_coherence_query_dedups_reemissions() -> None:
    # 2026-07-13: the crypto record-path re-emits every bracket per poll cycle,
    # so the Σp must be taken over DISTINCT contracts (earliest predicted_at),
    # not raw re-emitted rows — else a coherent Σp≈1 partition reads as Σp=806
    # and false-FAILs the whole measurement hero. Pin the dedup into the query.
    from sibyl.monitoring.measurement_health import _BRACKET_COHERENCE_SELECT

    q = " ".join(_BRACKET_COHERENCE_SELECT.split())
    assert "DISTINCT ON (domain, event_ticker, model_id, model_version, contract_id)" in q
    assert "predicted_at ASC" in q  # earliest = decision-time
    # prediction_id (unique, NOT-NULL) is the total-ordering tiebreaker so the
    # DISTINCT ON winner is deterministic across planner runs (no flaky verdict).
    assert "predicted_at ASC, prediction_id ASC" in q
    # NULL contract_ids must be excluded so they can't collapse into one
    # synthetic leg and distort the per-event Σp / n_legs.
    assert "contract_id IS NOT NULL" in q
    # P0 (2026-07-13): a crypto event carries legs from MULTIPLE models
    # (production directional/ensemble + the ADR-023 shadow_forecaster). Summing
    # across them builds a Frankenstein partition that can't sum to 1, so the Σp
    # must be taken PER (model_id, model_version) — the same key the RPS scorer +
    # paired comparator use.
    assert "GROUP BY domain, event_ticker, model_id, model_version" in q


class TestQuarantineFilterPresence:
    """Lock the quarantine exclusion into every ledger-reading SQL constant.

    The pure evaluators are tested with injected row dicts, so a refactor that
    drops the SQL-side filter would pass every behavioral test while the
    3,226 quarantined unresolvable_instrument rows (E4, 2026-07-17) resurrect
    the perpetual stale_open FAIL. Static assertion = cheap insurance, same
    pattern as the drill-script static tests.
    """

    def test_all_ledger_selects_exclude_quarantined(self):
        from sibyl.monitoring import measurement_health as mh

        for const_name in (
            "_LEDGER_HEALTH_SELECT",
            "_INCOMPLETE_EVENTS_SELECT",
            "_BRACKET_COHERENCE_SELECT",
            "_STALE_OPEN_SELECT",
            "_COST_ACCOUNTING_SELECT",
        ):
            sql = getattr(mh, const_name)
            assert "COALESCE(quarantined, FALSE) = FALSE" in sql, (
                f"{const_name} lost its quarantine exclusion — quarantined rows "
                "(lookahead_contaminated / unresolvable_instrument) must be "
                "excluded from all health accounting, mirroring the scoreboard"
            )


class TestCostAccountingSql:
    """Static locks on ``_COST_ACCOUNTING_SELECT`` — the falsifiability guard.

    The behavioral tests inject counter dicts, so a refactor that silently drops
    the ``IS DISTINCT FROM`` comparison (turning the check back into an
    always-green tautology) would pass every one of them.
    """

    def test_query_actually_compares_realized_against_gross_minus_cost(self) -> None:
        from sibyl.monitoring import measurement_health as mh

        sql = mh._COST_ACCOUNTING_SELECT
        assert "realized_pnl_cents IS DISTINCT FROM gross_pnl_cents - cost_cents" in sql
        assert "cost_cents IS NOT NULL" in sql
        # The executed denominator must be counted SEPARATELY from the costed
        # numerator, or "0 costed rows" is indistinguishable from "0 violations".
        assert "n_executed" in sql and "n_costed" in sql

    def test_query_restricts_the_denominator_to_traded_rows(self) -> None:
        """The executed cohort must exclude every never-traded settle.

        The behavioral fakes apply this filter in Python, so only a static
        assertion catches the SQL losing it — after which every forecast-only
        domain would amber for a fee it never incurred.
        """
        from sibyl.monitoring.measurement_health import (
            _COST_ACCOUNTING_SELECT,
            FORECAST_SETTLE_REASONS,
        )

        assert "settled_at IS NOT NULL" in _COST_ACCOUNTING_SELECT
        assert "gross_pnl_cents IS NOT NULL" in _COST_ACCOUNTING_SELECT
        assert "COALESCE(record_only, FALSE) = FALSE" in _COST_ACCOUNTING_SELECT
        assert "COALESCE(settle_reason, '') NOT IN (" in _COST_ACCOUNTING_SELECT
        for reason in FORECAST_SETTLE_REASONS:
            assert f"'{reason}'" in _COST_ACCOUNTING_SELECT, reason

    def test_query_has_no_bare_percent_literal(self) -> None:
        # fetch_all_dicts passes params through psycopg's %-interpolation even
        # with an empty tuple, so a literal LIKE 'x%' would raise at runtime —
        # which the fail-soft wrapper would swallow into a degraded report.
        from sibyl.monitoring import measurement_health as mh

        assert "%" not in mh._COST_ACCOUNTING_SELECT

    def test_forecast_settle_reasons_cover_every_never_traded_writer(self) -> None:
        """Drift lock: the reasons that mean "settled but never traded".

        A new forecast-flavoured settle_reason that is not listed here would be
        counted as an EXECUTED row, so its permanently-NULL cost would amber a
        cohort that never incurred a fee.
        """
        from sibyl.learning.settlement_reconciler import (
            SETTLE_REASON_API,
            SETTLE_REASON_CACHE,
        )
        from sibyl.monitoring.measurement_health import FORECAST_SETTLE_REASONS

        assert "forecast" in FORECAST_SETTLE_REASONS  # mark_settled_forecasts default
        assert SETTLE_REASON_CACHE in FORECAST_SETTLE_REASONS
        assert SETTLE_REASON_API in FORECAST_SETTLE_REASONS


# ── class-aware stale-open windows (M5: NFL season futures) ──────────────────


class TestStaleOpenClassOverrides:
    """``STALE_OPEN_CLASS_OVERRIDES``: open-by-design contract classes age on
    their OWN window instead of being excluded (exclusion = a blind spot; a
    KXNFL WIN future still open in March must still page)."""

    def test_query_builder_plain_domain_uses_static_select(self) -> None:
        from sibyl.monitoring import measurement_health as mh

        now = datetime(2026, 7, 24, tzinfo=UTC)
        sql, params = mh._stale_open_query("crypto", now)
        assert sql == mh._STALE_OPEN_SELECT
        cutoff, domain = params
        assert domain == "crypto"
        assert cutoff == now - timedelta(hours=mh.STALE_OPEN_THRESHOLD_HOURS["crypto"])

    def test_query_builder_nfl_builds_case_with_bound_patterns(self) -> None:
        from sibyl.monitoring import measurement_health as mh

        now = datetime(2026, 7, 24, tzinfo=UTC)
        sql, params = mh._stale_open_query("nfl", now)
        assert "CASE WHEN contract_id LIKE %s THEN predicted_at < %s" in sql
        assert "ELSE predicted_at < %s END" in sql
        # Quarantine exclusion must survive the dynamic build too.
        assert "COALESCE(quarantined, FALSE) = FALSE" in sql
        (pattern, hours) = mh.STALE_OPEN_CLASS_OVERRIDES["nfl"][0]
        assert params == (
            pattern,
            now - timedelta(hours=hours),
            now - timedelta(hours=mh.STALE_OPEN_THRESHOLD_HOURS["nfl"]),
            "nfl",
        )

    def test_nfl_pattern_matches_futures_not_games(self) -> None:
        from sibyl.monitoring.measurement_health import STALE_OPEN_CLASS_OVERRIDES

        (pattern, hours) = STALE_OPEN_CLASS_OVERRIDES["nfl"][0]
        like = re.compile(pattern.replace("%", ".*") + r"\Z")
        assert like.match("KXNFL-26-WIN-KC")  # season champion future (live shape)
        assert like.match("KXNFL-27-AFCCHAMP-BUF")  # future season classes too
        assert not like.match("KXNFLGAME-26SEP10DETGB-DET")  # weekly game series
        # The class window must exceed a July→February open span (~215d).
        assert hours >= 24 * 220

    def test_report_nfl_futures_age_on_class_window(self) -> None:
        """A 20-day-old open WIN future is IN-window (240d) — stale_open passes;
        a 20-day-old open GAME row on the same series still trips (48h)."""
        series = [
            _series_row(
                model_id="nfl_v4",
                model_version=4,
                domain="nfl",
                metric_kind="brier",
                n=30,
                computed_at=_NOW,
                brier=0.2,
                brier_ci_low=0.18,
                brier_ci_high=0.22,
            )
        ]
        old = _NOW - timedelta(days=20)
        ledger = [
            _ledger_row(domain="nfl", contract_id=f"C{i}", model_id="nfl_v4", model_version=4)
            for i in range(30)
        ]
        futures_only = ledger + [
            _ledger_row(
                domain="nfl",
                contract_id=f"KXNFL-26-WIN-T{i}",
                model_id="nfl_v4",
                model_version=4,
                settled=False,
                predicted_at=old,
            )
            for i in range(15)
        ]
        report = measurement_health(FakeDb(series_rows=series, ledger_rows=futures_only))
        s = report.series[0]
        assert next(c for c in s.checks if c.name == "stale_open").status == "pass"

        with_game_row = futures_only + [
            _ledger_row(
                domain="nfl",
                contract_id="KXNFLGAME-26JUL04DETGB-DET",
                model_id="nfl_v4",
                model_version=4,
                settled=False,
                predicted_at=old,
            )
        ]
        report2 = measurement_health(FakeDb(series_rows=series, ledger_rows=with_game_row))
        s2 = report2.series[0]
        assert next(c for c in s2.checks if c.name == "stale_open").status == "warn"


# ── equities stale-open window (ADR-027 slate ledger) ────────────────────────


class TestEquitiesStaleOpenWindow:
    """``STALE_OPEN_THRESHOLD_HOURS['equities']`` — the prerequisite that kept
    ``execution/equities_slate_ledger.py`` dark.

    An equities slate row is open BY DESIGN for the whole production forward
    horizon: ``festina backtest-ic --horizon-days`` defaults to 90 calendar
    days and ``forward_returns.excess_forward_return`` snaps ``T+H`` forward by
    up to ``max_slippage_days=5`` more calendar days to land on a trading bar.
    On the 30-day DEFAULT window every correctly-open row is "aged", so the
    domain WARNs immediately and FAILs past ``STALE_OPEN_FAIL_COUNT`` — the
    measurement surface would go red on correct behaviour.
    """

    # The last instant a correctly-behaving slate row can still be open:
    # 90d production horizon + 5d of trading-bar snap-forward.
    _MAX_CORRECT_OPEN_DAYS = 95

    def test_a_correctly_open_95d_slate_row_is_not_aged(self) -> None:
        from sibyl.monitoring import measurement_health as mh

        now = datetime(2026, 8, 1, tzinfo=UTC)
        sql, params = mh._stale_open_query("equities", now)
        assert sql == mh._STALE_OPEN_SELECT  # no class overrides for equities
        cutoff, domain = params
        assert domain == "equities"
        predicted_at = now - timedelta(days=self._MAX_CORRECT_OPEN_DAYS)
        assert predicted_at >= cutoff, (
            "a 95d-old equities slate row is open BY DESIGN (90d horizon + 5d "
            "trading-bar snap) — flagging it makes the health surface red on "
            "correct behaviour"
        )

    def test_the_30d_default_would_have_flagged_it(self) -> None:
        """Falsifies the fix: without an explicit entry equities takes the
        default, and the default cannot hold a 95d-horizon row."""
        from sibyl.monitoring import measurement_health as mh

        assert mh.DEFAULT_STALE_OPEN_THRESHOLD_HOURS < 24 * self._MAX_CORRECT_OPEN_DAYS
        assert "equities" in mh.STALE_OPEN_THRESHOLD_HOURS
        assert mh.STALE_OPEN_THRESHOLD_HOURS["equities"] >= 24 * self._MAX_CORRECT_OPEN_DAYS

    def test_a_genuinely_dropped_settlement_still_ages(self) -> None:
        """The window must stay a BOUND, not an exemption: a slate row still
        open six months after its decision is a real settler drop and must
        still page."""
        from sibyl.monitoring import measurement_health as mh

        now = datetime(2026, 8, 1, tzinfo=UTC)
        _sql, (cutoff, _domain) = mh._stale_open_query("equities", now)
        assert now - timedelta(days=180) < cutoff

    def test_freshness_and_stale_open_windows_stay_consistent(self) -> None:
        """A domain whose rows are open for 95d cannot have a stale-open window
        SHORTER than the cadence at which its series is expected to refresh."""
        from sibyl.monitoring import measurement_health as mh

        assert (
            mh.STALE_OPEN_THRESHOLD_HOURS["equities"] >= mh.DOMAIN_STALENESS_WARN_HOURS["equities"]
        )
