"""#2519 (SP4, sports-04): NHL Cup / conference / division futures are gated off.

ADR-031. The only futures "model" wired into ``NHLPredictionModel`` is a
16-team playoff-bracket Monte Carlo. It is seeded from the CURRENT standings
(top 4 per division). The venue's ``KXNHL-<YY>-*`` contracts settle on the
season's champion, which is a different event while the regular season is
being played. On 2026-10-09 the dashboard showed KXNHL-27-CAR at model 0.3102,
confidence 0.9, +21c against a 10c ask, and the 15 rows summed to exactly 1.0.

These tests drive the real entry points:

* ``NHLPredictionModel.predict_full``: the chokepoint every consumer calls
  (directional strategy, hybrid, shadow forecaster, dashboard scanner);
* ``DirectionalStrategy._get_prediction``: the NHL paper book's trade path
  (registry, plugin, model, then the PredictionQualityGate);
* ``compute_snapshot([NHLOpportunityScanner])``: the producer of the
  Sports and Tomorrow rows.

The DB stub serves week-1 standings and a slate of results, so at the base SHA
the bracket sim really runs and prices CAR confidently. The control is a
regular game moneyline, which must come out unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.nhl.market_scanner import NHLScanResult
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.domains.nhl.parser import NHLContractParser
from sibyl.domains.nhl.plugin import NHLDomainPlugin
from sibyl.domains.registry import DomainRegistry
from sibyl.monitoring.opportunities.base import DomainStatus, OpportunityStatus
from sibyl.monitoring.opportunities.nhl import NHLOpportunityScanner
from sibyl.monitoring.opportunities.snapshot import compute_snapshot
from sibyl.risk.prediction_quality_gate import PredictionQualityGate
from sibyl.trading.directional import DirectionalStrategy

_PAGES = Path(__file__).resolve().parents[4] / "src/sibyl/monitoring/static/portal/pages"

CUP = "KXNHL-27-CAR"
FUTURES_TICKERS = (CUP, "KXNHL-27-CONF-E-CAR", "KXNHL-27-DIV-MET-CAR")
MONEYLINE = "KXNHLGAME-26OCT15BOSTOR-BOS"

# Kalshi-code division membership, with each division's listed order = its
# standings order and its Elo order (the earlier team wins every game below).
_DIVISIONS = {
    "M": ["CAR", "NJ", "NYR", "WSH", "PIT", "PHI", "NYI", "CBJ"],
    "A": ["TB", "TOR", "FLA", "BOS", "BUF", "OTT", "DET", "MTL"],
    "C": ["COL", "DAL", "WPG", "MIN", "STL", "NSH", "UTA", "CHI"],
    "P": ["EDM", "VGK", "LA", "VAN", "CGY", "SEA", "ANA", "SJ"],
}


def _week_one_standings() -> pd.DataFrame:
    rows = []
    for div, teams in _DIVISIONS.items():
        for rank, team in enumerate(teams):
            pts = 8 - rank + (2 if team == "CAR" else 0)
            rows.append(
                {
                    "team": team,
                    "division": div,
                    "points": pts,
                    "regulation_wins": pts // 2,
                    "as_of_date": date.today(),
                    "season": 2027,
                }
            )
    return pd.DataFrame(rows).sort_values(["points", "regulation_wins"], ascending=False)


def _results() -> pd.DataFrame:
    rows = []
    for teams in _DIVISIONS.values():
        for i, winner in enumerate(teams):
            for loser in teams[i + 1 :]:
                rows.append(
                    {
                        "season": 2027,
                        "game_date": date(2026, 10, 8),
                        "home_team": winner,
                        "away_team": loser,
                        "home_score": 5 if winner == "CAR" else 3,
                        "away_score": 1,
                        "game_type": "REG",
                        "overtime": False,
                    }
                )
    return pd.DataFrame(rows)


class _WeekOneDB:
    """``fetch_dataframe`` stub: the futures path's only DB seam."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def fetch_dataframe(self, sql: str, params: Any = ()) -> pd.DataFrame:
        self.queries.append(sql)
        if "FROM nhl_standings" in sql:
            return _week_one_standings()
        if "FROM nhl_games" in sql:
            return _results()
        return pd.DataFrame()


class _StubProba:
    def predict_proba(self, X):  # noqa: N803 (sklearn convention)
        return np.array([[0.3, 0.7]])  # home_win_prob = 0.7


class _StubReg:
    def __init__(self, value: float) -> None:
        self._v = value

    def predict(self, X):  # noqa: N803
        return np.array([self._v])


def _model(monkeypatch: pytest.MonkeyPatch, db: _WeekOneDB) -> NHLPredictionModel:
    """A loaded NHL model (game sub-models stubbed, the test_neutral_scoring_fix
    idiom) over the week-1 DB, so both branches of predict_full are live."""
    m = NHLPredictionModel(db=db)
    m._loaded = True
    m._win_prob_model = _StubProba()
    m._spread_model = _StubReg(1.0)
    m._total_model = _StubReg(6.0)
    m._feature_names = ["f0"]
    m._puck_std = 2.0  # confidence 0.75 when extraction runs
    monkeypatch.setattr(m, "_extract_features", lambda game, ctx: {"f0": 1.0})
    return m


def _meta(ticker: str):
    meta = NHLContractParser().parse(ticker)
    assert meta is not None, ticker
    return meta


# ---------------------------------------------------------------------------
# The model: no edge, no signal, a logged reason
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ticker", FUTURES_TICKERS)
def test_futures_contract_emits_no_signal(monkeypatch: pytest.MonkeyPatch, ticker: str) -> None:
    db = _WeekOneDB()
    m = _model(monkeypatch, db)

    result = m.predict_full(ticker, _meta(ticker))

    assert result["should_trade"] is False
    assert result["confidence"] == 0.0
    assert result["probability"] == 0.5
    assert result["model_type"] == "futures_gated"
    assert "ADR-031" in result["gated_reason"]
    # The bracket sim never ran, so the week-1 standings were never read.
    assert m._futures_model is None
    assert db.queries == []


def test_gate_reason_logged_once_per_contract_type(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    m = _model(monkeypatch, _WeekOneDB())
    caplog.set_level(logging.DEBUG, logger="sibyl.domains.nhl.model")

    for ticker in (CUP, "KXNHL-27-COL", "KXNHL-27-CONF-E-CAR"):
        m.predict_full(ticker, _meta(ticker))

    gated = [r for r in caplog.records if r.levelno == logging.WARNING and "#2519" in r.message]
    assert [r.message.split(" ")[1] for r in gated] == ["stanley_cup", "conference"]
    assert CUP in gated[0].message


def test_directional_strategy_gets_no_prediction_for_the_cup_contract(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The NHL paper book's trade path: registry -> plugin -> model -> PQG. The
    Cup contract yields no prediction, so no signal; the moneyline still does."""
    db = _WeekOneDB()
    plugin = NHLDomainPlugin()
    plugin._db = db
    plugin._model = _model(monkeypatch, db)
    registry = DomainRegistry()
    registry.register(plugin)
    strategy = DirectionalStrategy(registry=registry)
    caplog.set_level(logging.WARNING, logger="sibyl.trading.directional")

    assert strategy._get_prediction(CUP) is None
    blocked = [r.message for r in caplog.records if r.message.startswith("Quality gate blocked")]
    assert len(blocked) == 1
    assert CUP in blocked[0]
    assert "model_should_trade=False (futures_gated)" in blocked[0]

    game = strategy._get_prediction(MONEYLINE)  # control
    assert game is not None
    assert game.probability == pytest.approx(0.3)
    assert game.confidence == pytest.approx(0.75)


def test_moneyline_control_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: a regular game contract still runs the game model, untouched."""
    m = _model(monkeypatch, _WeekOneDB())

    result = m.predict_full(
        MONEYLINE,
        _meta(MONEYLINE),
        home_team="TOR",
        away_team="BOS",
        games_df=pd.DataFrame({"x": [1]}),
    )

    assert result["probability"] == pytest.approx(0.3)  # BOS is away: 1 - 0.7
    assert result["confidence"] == pytest.approx(0.75)
    assert "should_trade" not in result
    assert "model_type" not in result
    assert PredictionQualityGate().check(result).passed is True


# ---------------------------------------------------------------------------
# The dashboard: the Sports/Tomorrow snapshot carries no Cup edge
# ---------------------------------------------------------------------------


def _scan_result(ticker: str, yes_ask: int, group: str) -> NHLScanResult:
    return NHLScanResult(
        ticker=ticker,
        event_ticker=ticker.rsplit("-", 1)[0],
        title=ticker,
        status="open",
        market_type="binary",
        yes_bid=yes_ask - 1,
        yes_ask=yes_ask,
        last_price=yes_ask,
        volume=100,
        open_interest=500,
        expiry=None,
        market_group=group,
        parsed=_meta(ticker),
    )


def _snapshot_rows(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    db = _WeekOneDB()
    scanner = NHLOpportunityScanner(nhl_db=db)  # type: ignore[arg-type]
    scanner._model = _model(monkeypatch, db)
    scanner._standings_season_cache = 2027  # the season guard cannot fire (finding)
    markets = [_scan_result(CUP, 10, "futures"), _scan_result(MONEYLINE, 40, "game")]
    frames = {
        "games_df": pd.DataFrame({"game_date": [date(2026, 10, 8)], "x": [1]}),
        "goalie_df": pd.DataFrame(),
        "skater_df": pd.DataFrame(),
        "rosters_df": pd.DataFrame(),
        "standings_df": pd.DataFrame(),
    }

    async def _markets() -> list[NHLScanResult]:
        return markets

    async def _no_odds() -> dict:
        return {}

    async def _status(today: date | None = None) -> DomainStatus:
        return DomainStatus("nhl", OpportunityStatus.REGULAR_SEASON, "Regular season")

    monkeypatch.setattr(scanner, "_fetch_open_kalshi_markets", _markets)
    monkeypatch.setattr(scanner, "_ensure_model", lambda: None)
    monkeypatch.setattr(scanner, "_load_supporting", lambda: frames)
    monkeypatch.setattr(scanner, "_fetch_odds", _no_odds)
    monkeypatch.setattr(scanner, "status", _status)

    snap = asyncio.run(compute_snapshot([scanner])).to_dict()
    nhl = snap["domains"]["nhl"]
    assert nhl["scanner_error"] is None
    return {row["contract_id"]: row for row in nhl["opportunities"]}


def test_snapshot_cup_row_has_no_model_edge(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _snapshot_rows(monkeypatch)

    cup = rows[CUP]
    assert cup["model_prob"] is None
    assert cup["edge_vs_market_cents"] is None
    assert cup["edge_vs_reference_cents"] is None
    assert cup["ev_per_dollar"] is None
    assert cup["model_confidence"] == 0.0
    assert "#2519" in cup["model_notes"]
    assert "bracket sims" not in cup["model_notes"]


def test_snapshot_moneyline_row_control_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: the game row in the same snapshot is priced as before."""
    game = _snapshot_rows(monkeypatch)[MONEYLINE]

    assert game["model_prob"] == pytest.approx(0.3)
    assert game["model_confidence"] == pytest.approx(0.75)
    assert game["edge_vs_market_cents"] == pytest.approx(30.0 - 40)


# ---------------------------------------------------------------------------
# Static checks over the page source (no browser in CI)
# ---------------------------------------------------------------------------


def test_tomorrow_top_pick_skips_rows_with_no_edge() -> None:
    """Tomorrow's Top contract never picks a null-edge row while any row has an
    edge, and a null edge renders as an em-dash rather than a number."""
    src = (_PAGES / "tomorrow.html").read_text()

    loop = re.search(r"for \(const opp of d\.opportunities\) \{(.*?)\n        \}", src, re.S)
    assert loop is not None
    body = loop.group(1)
    assert "const e = opp.edge_vs_reference_cents ?? opp.edge_vs_market_cents ?? null;" in body
    assert body.index("if (e == null) continue;") < body.index("topEdge = opp;")
    assert 'top_edge_cents: rawEdge == null ? "—" :' in src


def test_sports_page_renders_null_model_prob_as_dash() -> None:
    src = (_PAGES / "sports.html").read_text()

    assert 'if (p == null || isNaN(p)) return `<span class="sp-num dim">—</span>`;' in src
    assert 'if (cents == null || isNaN(cents)) sign = "na";' in src
