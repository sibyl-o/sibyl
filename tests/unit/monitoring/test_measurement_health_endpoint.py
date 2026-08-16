"""Endpoint test for ``/api/portal/measurement-health`` (read-only, fail-soft).

Mirrors the TestClient pattern in ``test_portal_routes.py``. Monkeypatches the
module's ``_get_db`` so the route exercises the real ``measurement_health``
report against an in-memory fake ledger/series — no real DB needed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_NOW = datetime.now(UTC)


class _FakeDb:
    """Minimal in-memory ledger+series fake (computes the three aggregate reads)."""

    def __init__(
        self, series_rows: list[dict[str, Any]], ledger_rows: list[dict[str, Any]]
    ) -> None:
        self._series = series_rows
        self._ledger = ledger_rows

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        if "FROM model_performance_series" in query:
            return list(self._series)
        if "n_incomplete_events" in query:
            return []
        if "aged_open" in query:  # per-domain stale-open (default or class-override CASE)
            assert params is not None
            # (cutoff, domain) — or (pat1, cut1, …, default_cutoff, domain) for
            # STALE_OPEN_CLASS_OVERRIDES domains; this endpoint fake only needs
            # the DEFAULT cutoff (its rows never match an override pattern).
            domain = params[-1]
            cutoff = params[0] if len(params) == 2 else params[-2]
            stale_by_key: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
            for r in self._ledger:
                if r["domain"] != domain:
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
                    if x.get("predicted_at") is not None and x["predicted_at"] < cutoff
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
        if "n_costed" in query:  # cost-accounting coverage (gross-vs-net)
            from sibyl.monitoring.measurement_health import FORECAST_SETTLE_REASONS

            cost_by_key: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
            for r in self._ledger:
                if r.get("settled_at") is None or r.get("gross_pnl_cents") is None:
                    continue
                if r.get("record_only"):
                    continue
                if (r.get("settle_reason") or "") in FORECAST_SETTLE_REASONS:
                    continue
                cost_by_key.setdefault((r["model_id"], r["model_version"], r["domain"]), []).append(
                    r
                )
            return [
                {
                    "model_id": mid,
                    "model_version": mver,
                    "domain": dom,
                    "n_executed": len(rows),
                    "n_costed": sum(1 for x in rows if x.get("cost_cents") is not None),
                    "n_cost_negative": sum(1 for x in rows if (x.get("cost_cents") or 0) < 0),
                    "n_cost_inconsistent": sum(
                        1
                        for x in rows
                        if x.get("cost_cents") is not None
                        and x.get("realized_pnl_cents") != x["gross_pnl_cents"] - x["cost_cents"]
                    ),
                }
                for (mid, mver, dom), rows in cost_by_key.items()
            ]
        if "FROM alpha_event_ledger" in query:
            by_key: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
            for r in self._ledger:
                by_key.setdefault((r["model_id"], r["model_version"], r["domain"]), []).append(r)
            out: list[dict[str, Any]] = []
            for (mid, mver, dom), rows in by_key.items():
                settled = [x for x in rows if x.get("settled_at") is not None]
                out.append(
                    {
                        "model_id": mid,
                        "model_version": mver,
                        "domain": dom,
                        "total_rows": len(rows),
                        "settled_rows": len(settled),
                        "open_rows": len(rows) - len(settled),
                        "distinct_contracts": len({x["contract_id"] for x in settled}),
                        "distinct_events": len(
                            {x["event_ticker"] for x in settled if x.get("event_ticker")}
                        ),
                    }
                )
            return out
        raise AssertionError(query)


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


def _make_client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app

    return TestClient(create_app(project_root))


def _series_row() -> dict[str, Any]:
    return {
        "model_id": "nfl_v3",
        "model_version": 3,
        "domain": "nfl",
        "metric_kind": "brier",
        "n_observations": 50,
        "n_events": None,
        "rank_ic": None,
        "brier": 0.2,
        "rps": None,
        "rank_ic_ci_low": None,
        "rank_ic_ci_high": None,
        "brier_ci_low": 0.18,
        "brier_ci_high": 0.22,
        "rps_ci_low": None,
        "rps_ci_high": None,
        "low_sample": False,
        "computed_at": _NOW,
    }


def _seed_sleeve(project_root: Path, strategy: str, points: list[tuple[str, int]]) -> None:
    sleeves = project_root / "data" / "sleeves"
    sleeves.mkdir(parents=True, exist_ok=True)
    (sleeves / f"history_{strategy}.jsonl").write_text(
        "".join(json.dumps({"date": d, "nav_cents": nav}) + "\n" for d, nav in points)
    )


def test_endpoint_returns_report(project_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The route calls ``measurement_health()`` with NO arguments, so the liveness
    # section only reaches production if the report resolves its own data dir.
    # A live producer here is what makes this endpoint's "pass" honest.
    _seed_sleeve(
        project_root,
        "csp_ladder",
        [("2026-01-05", 1_000_000), (datetime.now(UTC).date().isoformat(), 1_000_500)],
    )
    ledger = [
        {
            "domain": "nfl",
            "contract_id": f"C{i}",
            "model_id": "nfl_v3",
            "model_version": 3,
            "settled_at": _NOW,
            "event_ticker": None,
            "is_backtest": False,
            # A fully-costed, internally-consistent EXECUTED settle so the
            # gross-vs-net invariant actually RUNS and holds here (an un-costed
            # cohort is reported as warn — see test_measurement_health.py).
            "gross_pnl_cents": 100,
            "cost_cents": 2,
            "realized_pnl_cents": 98,
            "settle_reason": None,
            "record_only": False,
        }
        for i in range(50)
    ]
    monkeypatch.setattr(
        "sibyl.monitoring.measurement_health._get_db",
        lambda: _FakeDb([_series_row()], ledger),
    )
    client = _make_client(project_root, monkeypatch)
    r = client.get("/api/portal/measurement-health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "pass"
    assert body["degraded"] is False
    assert len(body["series"]) == 1
    s = body["series"][0]
    assert s["domain"] == "nfl"
    assert s["metric_kind"] == "brier"
    assert any(c["name"] == "cardinality" for c in s["checks"])
    # The gross-vs-net invariant is serialized on the endpoint with its own
    # denominator, so an operator can tell "held" from "could not run".
    assert next(c for c in s["checks"] if c["name"] == "cost_accounting")["status"] == "pass"
    assert s["n_executed_settled"] == 50
    assert s["n_costed"] == 50
    assert [p["producer"] for p in body["producer_liveness"]] == ["csp_ladder"]
    assert body["producer_liveness"][0]["status"] == "pass"


def test_endpoint_surfaces_a_dead_producer(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Green must attest liveness, not just accrual: the SAME healthy ledger that
    reads ``pass`` above turns amber the moment a producer stops producing."""
    _seed_sleeve(project_root, "butterfly", [("2026-01-05", 1_000_000)])
    ledger = [
        {
            "domain": "nfl",
            "contract_id": f"C{i}",
            "model_id": "nfl_v3",
            "model_version": 3,
            "settled_at": _NOW,
            "event_ticker": None,
            "is_backtest": False,
            "gross_pnl_cents": 100,
            "cost_cents": 2,
            "realized_pnl_cents": 98,
            "settle_reason": None,
            "record_only": False,
        }
        for i in range(50)
    ]
    monkeypatch.setattr(
        "sibyl.monitoring.measurement_health._get_db",
        lambda: _FakeDb([_series_row()], ledger),
    )
    client = _make_client(project_root, monkeypatch)
    body = client.get("/api/portal/measurement-health").json()
    assert body["status"] == "warn"
    live = body["producer_liveness"][0]
    assert live["producer"] == "butterfly"
    assert live["status"] == "warn"
    assert live["nav_delta_cents"] == 0
    assert live["orders_in_window"] == 0


def test_endpoint_fail_soft_when_db_unavailable(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sibyl.monitoring.measurement_health._get_db", lambda: None)
    client = _make_client(project_root, monkeypatch)
    r = client.get("/api/portal/measurement-health")
    assert r.status_code == 200
    body = r.json()
    assert body["degraded"] is True
    assert body["series"] == []


def test_transient_skips_error_is_not_cached(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A degraded report (signal_settle_skips read failed) must NOT be memoised
    by the 30s cache — the next request retries and self-heals. A *health*
    endpoint must reflect the current state, not a pinned transient error.
    """
    ledger = [
        {
            "domain": "nfl",
            "contract_id": "C1",
            "model_id": "nfl_v3",
            "model_version": 3,
            "settled_at": _NOW,
            "event_ticker": None,
            "is_backtest": False,
        }
    ]
    monkeypatch.setattr(
        "sibyl.monitoring.measurement_health._get_db",
        lambda: _FakeDb([_series_row()], ledger),
    )
    calls = {"n": 0}

    def _flaky_skips(_root: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient checkpoint read blip")
        return {"books": [], "by_reason": {}, "total": 0}

    monkeypatch.setattr(
        "sibyl.monitoring.measurement_health.collect_signal_settle_skips", _flaky_skips
    )
    client = _make_client(project_root, monkeypatch)

    r1 = client.get("/api/portal/measurement-health")
    assert r1.status_code == 200
    assert r1.json()["signal_settle_skips"].get("error"), "1st call surfaces the soft-fail"

    r2 = client.get("/api/portal/measurement-health")
    assert r2.status_code == 200
    assert not r2.json()["signal_settle_skips"].get("error"), (
        "degraded report must not be cached — the retry self-heals"
    )
    assert calls["n"] == 2, "second request re-ran the loader (not served from cache)"
