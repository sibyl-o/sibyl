"""Tests for the observe-only ADR-021 measurement-health invariants.

Covers the pure invariant evaluation (each PASS/INFO/WARN/FAIL status) and the
DB-backed report against an in-memory fake ``alpha_event_ledger`` +
``model_performance_series`` — including the production-found silent defects:
re-emission bloat (settled_rows >> distinct contracts → WARN) and the
series↔ledger cardinality cross-check (series n EXCEEDS the distinct settled
predictions → FAIL, the real #1133 score-time-dedup regression guard).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sibyl.monitoring.measurement_health import (
    MIN_OBSERVATIONS_TRUSTWORTHY,
    REEMISSION_RATIO_WARN,
    InvariantCheck,
    MeasurementHealthReport,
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
) -> dict[str, Any]:
    return {
        "domain": domain,
        "contract_id": contract_id,
        "model_id": model_id,
        "model_version": model_version,
        "settled_at": _NOW if settled else None,
        "event_ticker": event_ticker,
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


def test_report_unscored_ledger_domain_surfaced() -> None:
    # economics has settled ledger rows but NO series → surfaced as unscored.
    ledger = [_ledger_row(domain="economics", contract_id=f"E{i}") for i in range(7)]
    report = measurement_health(FakeDb(series_rows=[], ledger_rows=ledger))
    assert len(report.unscored_ledger_domains) == 1
    u = report.unscored_ledger_domains[0]
    assert u.domain == "economics"
    assert u.settled_rows == 7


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
