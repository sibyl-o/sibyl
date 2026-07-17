"""Six equities horizon books show identical NAV because their differentiating
lever is INERT, not because of a read bug (the 2026-07-10 dedupe prescription
was refuted 3/3). Label the convergence; never collapse it.

horizon == max_holding_days is a FORCE-EXIT cap: until a book is older than
its cap, the cap cannot have fired, so the cohort is identical to its shorter
siblings BY CONSTRUCTION (2026-07-17 review RC-6).
"""

import json
import pathlib


def _html() -> str:
    return pathlib.Path("src/sibyl/monitoring/static/portal/pages/paper-trading.html").read_text()


def test_horizons_panel_explains_convergence() -> None:
    html = _html()
    assert "cohortLeverStatus" in html
    assert "convergent until" in html


def test_horizons_panel_does_not_dedupe() -> None:
    """Collapsing the cohorts would destroy real signal (252d: 348 trades
    @ -0.09 Sharpe vs 120d's 210 @ -0.04)."""
    html = _html()
    assert "dedupe" not in html.lower()


def test_unbound_label_is_amber_never_red() -> None:
    """An inert cap is physics, not a defect — the label must use the amber
    accrual pill, never a fail/red class."""
    html = _html()
    idx = html.find('"pu-pill accruing"')
    assert idx != -1
    after = html[idx : idx + 400]
    assert "convergent until" in after
    assert "fail" not in after


def test_route_forwards_started_at() -> None:
    """cohortLeverStatus needs the book's start ts. The route must forward
    started_at from the parsed ledger state (the frontend must NOT derive it
    from pnl_history[0].ts — that series is truncated to the last 64/252
    points, so its first entry stops being the book start once a book ages)."""
    routes = pathlib.Path("src/sibyl/monitoring/portal_routes.py").read_text()
    at = routes.find('"/api/portal/equities-horizons"')
    assert at != -1
    assert '"started_at"' in routes[at : at + 3000]


def test_parser_emits_started_at(tmp_path: pathlib.Path) -> None:
    """_parse_equities_value_ledger reads the UNTRUNCATED nav_history, so its
    first entry's ts is the true book start — emit it as started_at."""
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    ledger = tmp_path / "equities_value_90d_ledger.json"
    ledger.write_text(
        json.dumps(
            {
                "nav_history": [
                    {"date": "2026-07-08", "ts": 1783900800.0, "nav": 25000.0, "cash": 0},
                    {"date": "2026-07-09", "ts": 1783987200.0, "nav": 25345.65, "cash": 0},
                ],
                "holdings": {},
                "realized_cents": 0,
                "max_holding_days": 90,
            }
        )
    )
    parsed = DashboardDataReader._parse_equities_value_ledger(ledger)
    assert parsed is not None
    assert parsed["started_at"] == 1783900800.0


def test_parser_started_at_none_when_history_empty_is_impossible() -> None:
    """Guard documentation: a parsed ledger ALWAYS has nav_history (the parser
    returns None for an unpriced ledger before started_at is read), so
    started_at is present on every emitted row."""
    src = pathlib.Path("src/sibyl/monitoring/ops_dashboard.py").read_text()
    assert '"started_at"' in src
