"""Exercise raw exchange/DB boundaries through real sports cohort plumbing."""

from __future__ import annotations

import importlib
import importlib.util
import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.shared.cohort_runner import TabularCohortShadowRunner
from sibyl.domains.shared.tabular_single_expert import TabularSingleExpertPredictor
from sibyl.learning.alpha_event_ledger import AlphaEventLedger

CASES = {
    "nfl": {
        "prefix": "KXNFLGAME-27JAN10JACLAR",
        "home_suffix": "LAR",
        "away_suffix": "JAC",
        "home": "LA",
        "away": "JAX",
        "season": 2026,
        "day": "2027-01-10",
        "feature": "opening_consensus",
        "value": -4.5,
        "excluded": ["KXSB-27-KC", "KXNFL-26-WIN-KC", "KXNFL-26-TOTAL-KC-BAL-45.5"],
    },
    "mlb": {
        "prefix": "KXMLBGAME-26SEP151910SFLAD",
        "home_suffix": "LAD",
        "away_suffix": "SF",
        "home": "LAD",
        "away": "SFG",
        "season": 2026,
        "day": "2026-09-15",
        "feature": "home_starter_era_14g",
        "value": 3.0,
        "excluded": ["KXMLB-26-WS-LAD", "KXMLB-26-WIN-LAD", "KXMLB-26-TOTAL-O8.5"],
    },
    "nhl": {
        "prefix": "KXNHLGAME-26OCT10TORBOS",
        "home_suffix": "BOS",
        "away_suffix": "TOR",
        "home": "BOS",
        "away": "TOR",
        "season": 2027,
        "day": "2026-10-10",
        "feature": "home_win_streak",
        "value": 3.0,
        "excluded": [
            "KXNHL-27-BOS",
            "KXNHLGAME-26OCT10TORBOS-TOTAL-O5.5",
            "KXNHLGAME-26OCT10TORBOS-PL-BOS-1.5",
        ],
    },
}


class _Exchange:
    """Raw Kalshi endpoint fixture; scanners and parsers are unpatched."""

    def __init__(self, case):
        self.case = case

    async def get_events(self, **kwargs):
        return [{"event_ticker": self.case["prefix"]}]

    async def get_markets(self, **kwargs):
        tickers = [
            f"{self.case['prefix']}-{self.case['home_suffix']}",
            f"{self.case['prefix']}-{self.case['away_suffix']}",
            *self.case["excluded"],
            "UNPARSEABLE",
        ]
        return [
            {"ticker": ticker, "status": "open", "yes_bid": 39, "yes_ask": 43} for ticker in tickers
        ]


class _Database:
    def __init__(self, domain, case, *, available=True):
        self.domain, self.case, self.available = domain, case, available
        self.queries = []

    def fetch_all(self, sql, params=None):
        self.queries.append((sql, params))
        if "SELECT DISTINCT season, week, home_team, away_team" in sql:
            if not self.available:
                return []
            # The resolver must use the canonical nflverse vocabulary.
            assert params[:2] == ("LA", "JAX")
            return [(2026, 19, "LA", "JAX")]
        return []

    def fetch_one(self, sql, params=None):
        self.queries.append((sql, params))
        if "SELECT game_id FROM games" in sql:
            assert params == ("LA", "JAX", 2026, 19)
            return ("2026_19_JAX_LA",)
        if "FROM odds_history" in sql:
            return (-4.5, 0.3, 45.0, 1.0, 5)
        return None

    def fetch_dataframe(self, sql, params=None):
        self.queries.append((sql, params))
        if not self.available:
            return pd.DataFrame()
        case = self.case
        if f"FROM {self.domain}_games" in sql:
            assert params == ([case["season"]],)
            day = pd.Timestamp(case["day"])
            rows = [
                {
                    "game_id": i,
                    "game_date": (day - pd.Timedelta(days=6 - i)).date(),
                    "season": case["season"],
                    "home_team": case["home"],
                    "away_team": case["away"],
                    "home_score": 5,
                    "away_score": 2,
                    "status": "Final",
                    "game_state": "FINAL",
                }
                for i in range(3)
            ]
            rows.append(
                dict(
                    rows[0],
                    game_id=3,
                    game_date=day.date(),
                    home_score=None,
                    away_score=None,
                    home_starter_id=11,
                    away_starter_id=22,
                    day_night="D",
                )
            )
            return pd.DataFrame(rows)
        if "FROM mlb_game_pitching" in sql:
            return pd.DataFrame(
                [
                    {
                        "player_id": player,
                        "game_date": "2026-09-09",
                        "is_starter": True,
                        "ip": 6.0,
                        "earned_runs": 2,
                        "walks": 1,
                        "hits_allowed": 4,
                        "strikeouts": 6,
                        "batters_faced": 24,
                        "pitches": 90,
                    }
                    for player in (11, 22)
                ]
            )
        return pd.DataFrame()


class _LedgerDatabase:
    def __init__(self):
        self.rows = []

    def execute(self, sql, params):
        assert sql.startswith("INSERT INTO alpha_event_ledger (")
        columns = sql.split("(", 1)[1].split(")", 1)[0].split(", ")
        self.rows.append(dict(zip(columns, params, strict=True)))


def _build_io(monkeypatch, domain, *, available=True):
    case = CASES[domain]
    db = _Database(domain, case, available=available)
    monkeypatch.setattr("sibyl.exchanges.kalshi.auth.KalshiAuth.from_env", lambda: object())
    monkeypatch.setattr(
        "sibyl.exchanges.kalshi.client.KalshiClient", lambda **kwargs: _Exchange(case)
    )
    monkeypatch.setattr("sibyl.db.get_db", lambda: db)
    db_module = importlib.import_module(f"sibyl.domains.{domain}.db")
    monkeypatch.setattr(db_module, f"{domain.upper()}Database", lambda *args: db)
    if domain != "nfl":
        plugin = importlib.import_module(f"sibyl.domains.{domain}.plugin")
        monkeypatch.setattr(plugin, f"_current_{domain}_season", lambda: case["season"])
    path = Path(__file__).resolve().parents[3] / "scripts" / f"run_{domain}_cohort_shadow.py"
    spec = importlib.util.spec_from_file_location(f"cohort_io_{domain}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module._build_live_io(), db)


def _predictor(domain):
    case = CASES[domain]

    class Classifier:
        def predict_proba(self, vector):
            assert vector[0, 0] == pytest.approx(case["value"])
            return np.array([[0.3, 0.7]])

    # Fixed learned-model boundary; real wrapper orders the extracted vector.
    pred = TabularSingleExpertPredictor.__new__(TabularSingleExpertPredictor)
    pred.model_id = f"{domain}_fixture_v1"
    pred.domain = domain
    pred.architecture = "xgboost_binary"
    pred._cohort_version = "fixture_v1"
    pred._feature_names = [case["feature"]]
    pred._model = Classifier()
    return pred


@pytest.mark.parametrize("domain", CASES)
@pytest.mark.parametrize("side", ["yes", "no"])
def test_real_scan_context_features_and_ledgers(monkeypatch, tmp_path, domain, side):
    scan, extract, db = _build_io(monkeypatch, domain)
    rows = scan()
    assert len(rows) == 2  # Exclude futures, totals, legacy no-matchup and unknown contracts.
    assert [row["is_home"] for row in rows] == [True, False]
    assert all(row["price_cents"] == 41 for row in rows)
    if domain == "nfl":
        assert all((row["season"], row["week"]) == (2026, 19) for row in rows)
        assert rows[0]["home_team"] == "LA"
        assert rows[0]["away_team"] == "JAX"
        assert any(params == ("LA", "JAX", date(2027, 1, 10)) for _, params in db.queries)
    else:
        assert rows[0]["game"]["away_team"] == CASES[domain]["away"]

    pred = _predictor(domain)
    ledger_db = _LedgerDatabase()
    decisions = tmp_path / "decisions.jsonl"
    runner = TabularCohortShadowRunner(
        domain=domain,
        predictors=[pred],
        decisions_path=decisions,
        model_versions={pred.model_id: 7},
        alpha_ledger=AlphaEventLedger(db=ledger_db),
    )
    module = importlib.import_module(f"sibyl.domains.{domain}.cohort_shadow_daemon")
    daemon = getattr(module, f"{domain.upper()}CohortShadowDaemon")(
        runner=runner,
        scan_contracts=scan,
        extract_features=extract,
        base_signal={"side": side, "is_home": True},  # Contract orientation must win.
    )
    assert daemon.cycle() == 2
    assert runner.stats.rows_recorded == 2
    json_rows = [json.loads(line) for line in decisions.read_text().splitlines()]
    assert [r["signal"]["model_prob"] for r in json_rows] == pytest.approx(
        [0.7, 0.3] if side == "yes" else [0.3, 0.7]
    )
    assert [r["signal"]["yes_prob"] for r in json_rows] == pytest.approx([0.7, 0.3])
    assert [r["predicted_prob"] for r in ledger_db.rows] == pytest.approx([0.7, 0.3])
    assert [r["contract_id"] for r in ledger_db.rows] == [r["contract_id"] for r in rows]
    assert all(r["model_id"] == pred.model_id for r in ledger_db.rows)
    assert all(r["model_version"] == 7 and r["record_only"] for r in ledger_db.rows)
    if domain == "mlb":
        assert extract(rows[0]["game"])["day_night"] == 0.0


@pytest.mark.parametrize("domain", CASES)
@pytest.mark.parametrize("missing", ["context", "trained_features", "empty_features"])
def test_missing_context_does_not_record(monkeypatch, tmp_path, domain, missing):
    scan, extract, _ = _build_io(monkeypatch, domain, available=missing != "context")
    if missing == "empty_features":
        extract = lambda *args: {}  # noqa: E731
    pred = _predictor(domain)
    if missing == "trained_features":
        pred._feature_names.append("unavailable_trained_feature")
    ledger_db = _LedgerDatabase()
    runner = TabularCohortShadowRunner(
        domain=domain,
        predictors=[pred],
        decisions_path=tmp_path / "missing.jsonl",
        model_versions={pred.model_id: 7},
        alpha_ledger=AlphaEventLedger(db=ledger_db),
    )
    module = importlib.import_module(f"sibyl.domains.{domain}.cohort_shadow_daemon")
    daemon = getattr(module, f"{domain.upper()}CohortShadowDaemon")(
        runner=runner, scan_contracts=scan, extract_features=extract
    )
    assert daemon.cycle() == (0 if missing == "context" else 2)
    assert runner.stats.rows_recorded == 0
    assert ledger_db.rows == []
    assert not (tmp_path / "missing.jsonl").exists()
