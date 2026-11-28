"""scripts/weather_venue_bar_report.py: bar v4's read-only report reads, and only reads."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parents[3]
_FIXTURE = (
    _REPO / "tests" / "unit" / "research" / "fixtures" / "weather_venue_bar" / "cohort_sample.json"
)


def _script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "weather_venue_bar_report", _REPO / "scripts" / "weather_venue_bar_report.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


S = _script()


class _FakeDb:
    """Serves the fixture's rows to the three queries, and records every query."""

    def __init__(self) -> None:
        raw = json.loads(_FIXTURE.read_text(encoding="utf-8"))
        ts = datetime.fromisoformat
        self.cohort = [
            {
                **r,
                "predicted_at": ts(r["predicted_at"]),
                "quote_observed_at": ts(r["quote_observed_at"]),
            }
            for r in raw["cohort"]
        ]
        self.legs = [{"ticker": t} for t in raw["legs"]]
        self.dets = [{**d, "fetched_at": ts(d["fetched_at"])} for d in raw["determinations"]]
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        self.queries.append((query, params or ()))
        if "alpha_event_ledger" in query:
            return self.cohort
        if "DISTINCT requested_ticker" in query:
            return self.legs
        return self.dets


def test_every_query_is_a_select():
    db = _FakeDb()
    as_of = datetime(2026, 11, 28, tzinfo=UTC)
    rows = S.load(db, start=datetime(2026, 9, 20, tzinfo=UTC), end=as_of, as_of=as_of)
    assert len(db.queries) == 3
    for q, _ in db.queries:
        head = q.strip().split()[0].upper()
        assert head == "SELECT", q
        for verb in ("INSERT", "UPDATE", "DELETE", "ALTER", "DROP", "CREATE"):
            assert verb not in q.upper()
    assert rows["cohort"] and rows["venue_legs"] and rows["determinations"]
    # The determinations query asks for every listed leg and every priced leg, as of the look.
    tickers, at = db.queries[2][1]
    assert at == as_of and set(tickers) >= {str(r["contract_id"]) for r in db.cohort}


def test_the_report_renders_and_the_look_is_void_under_the_stub():
    from sibyl.research import weather_venue_bar as vb
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR_V4

    db = _FakeDb()
    as_of = datetime(2026, 11, 28, tzinfo=UTC)
    rows = S.load(db, start=datetime(2026, 9, 20, tzinfo=UTC), end=as_of, as_of=as_of)
    events, excluded = vb.build_events(
        rows["cohort"], venue_legs=rows["venue_legs"], determinations=rows["determinations"],
        as_of=as_of,
    )  # fmt: skip
    rep = vb.score_run(
        events, vb.weekly_thetas(), fill=vb.RecorderNotBuilt(), look_at=as_of.isoformat(),
        matrix_tag="t", registered_at=None, r2_verdict=None,
    )  # fmt: skip
    text = S.render(rep, bar=WEATHER_PROMOTION_BAR_V4, build_excluded=excluded, as_of=as_of)
    assert "NOT REGISTERED" in text and "LOOK: VOID look_void_recorder_unavailable" in text
    assert "control 6 (θ⁰ selects nothing, control verdict FAIL): HOLDS" in text
    assert f"of {rep.pop.n_candidates}" in text
    assert rep.records and all(r.n_traded == 0 for r in rep.records)
    blob = S._jsonable(rep)
    json.dumps(blob, default=str)
    assert blob["look"][0] == vb.VOID


def test_main_forces_the_read_only_guc(monkeypatch):
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=5000")

    class _Stop(Exception):
        pass

    import sibyl.db as sdb

    def boom(*a: Any, **k: Any) -> Any:
        raise _Stop

    monkeypatch.setattr(sdb.SibylDatabase, "from_env", staticmethod(boom))
    import os

    try:
        S.main([])
    except _Stop:
        pass
    assert S.READ_ONLY_GUC in os.environ["PGOPTIONS"]
    assert "statement_timeout=5000" in os.environ["PGOPTIONS"]
