"""Tests for the observe-only ADR-021 measurement-health invariants.

Covers the pure invariant evaluation (each PASS/INFO/WARN/FAIL status) and the
DB-backed report against an in-memory fake ``alpha_event_ledger`` +
``model_performance_series`` — including the production-found silent defects:
re-emission bloat (settled_rows >> distinct contracts → WARN) and the
series↔ledger cardinality cross-check (series n EXCEEDS the distinct settled
predictions → FAIL, the real #1133 score-time-dedup regression guard).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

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
) -> dict[str, Any]:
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
    )
    base.update(over)
    return evaluate_series_invariants(**base)


def _status(checks: list[InvariantCheck], name: str) -> str:
    return next(c.status for c in checks if c.name == name)


def test_all_pass_healthy_series() -> None:
    checks, ratio = _eval()
    assert ratio == 1.0
    for name in ("reemission", "cardinality", "accounting", "freshness", "maturity"):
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


def test_report_healthy_series_overall_pass() -> None:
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
        ):
            sql = getattr(mh, const_name)
            assert "COALESCE(quarantined, FALSE) = FALSE" in sql, (
                f"{const_name} lost its quarantine exclusion — quarantined rows "
                "(lookahead_contaminated / unresolvable_instrument) must be "
                "excluded from all health accounting, mirroring the scoreboard"
            )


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
