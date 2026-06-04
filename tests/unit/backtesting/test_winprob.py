"""Tests for sibyl.backtesting.winprob (F11 shared win-probability types)."""

from __future__ import annotations

from datetime import date

from sibyl.backtesting.winprob import (
    WinProbPrediction,
    WinProbReport,
    WinProbSeasonReport,
    compute_season_metrics,
    winprob_metrics,
)


def _pred(prob: float, home: int, away: int) -> WinProbPrediction:
    return WinProbPrediction(
        game_id="g",
        season=2025,
        game_date=date(2025, 4, 1),
        home_team="AAA",
        away_team="BBB",
        predicted_win_prob=prob,
        home_score=home,
        away_score=away,
    )


def test_home_won_property() -> None:
    assert _pred(0.6, 3, 1).home_won is True
    assert _pred(0.6, 1, 3).home_won is False
    assert _pred(0.6, 2, 2).home_won is False  # tie counts as not-home-won


def test_winprob_metrics_basic() -> None:
    # Same fixture the autopilot NFL test uses: 3/4 correct, brier 0.2075.
    preds = [
        _pred(0.7, 3, 1),  # home won, correct
        _pred(0.3, 1, 3),  # away won, correct
        _pred(0.6, 3, 1),  # home won, correct
        _pred(0.7, 1, 3),  # away won, WRONG
    ]
    report = WinProbReport(season_reports=[WinProbSeasonReport(2025, 4, preds)])
    metrics = winprob_metrics(report)
    assert metrics["hit_rate"] == 0.75
    assert abs(metrics["ic"] - 0.17) < 0.01  # 1 - 0.2075/0.25


def test_winprob_metrics_empty_returns_empty() -> None:
    assert winprob_metrics(None) == {}
    assert winprob_metrics(WinProbReport(season_reports=[])) == {}
    assert winprob_metrics(WinProbReport(season_reports=[WinProbSeasonReport(2025, 0, [])])) == {}


def test_winprob_metrics_perfect_predictor() -> None:
    preds = [_pred(1.0, 3, 0), _pred(0.0, 0, 3)]
    report = WinProbReport(season_reports=[WinProbSeasonReport(2025, 2, preds)])
    metrics = winprob_metrics(report)
    assert metrics["hit_rate"] == 1.0
    assert metrics["ic"] == 1.0  # brier 0 → skill 1


def test_winprob_metrics_constant_half_is_zero_skill() -> None:
    preds = [_pred(0.5, 3, 0), _pred(0.5, 0, 3)]
    report = WinProbReport(season_reports=[WinProbSeasonReport(2025, 2, preds)])
    metrics = winprob_metrics(report)
    assert abs(metrics["ic"]) < 1e-9  # brier 0.25 → skill 0


def test_compute_season_metrics() -> None:
    acc, brier = compute_season_metrics([_pred(0.7, 3, 1), _pred(0.7, 1, 3)])
    assert acc == 0.5  # one right, one wrong
    assert abs(brier - ((0.3**2 + 0.7**2) / 2)) < 1e-9
    assert compute_season_metrics([]) == (0.0, 0.0)


def test_report_summary_runs() -> None:
    report = WinProbReport(
        season_reports=[WinProbSeasonReport(2025, 1, [_pred(0.7, 3, 1)])],
        train_start=2022,
        domain="nhl",
    )
    text = report.summary()
    assert "NHL" in text
    assert "hit_rate" in text
    # empty report still renders
    assert "No predictions" in WinProbReport(domain="mlb").summary()


def test_duck_typed_on_namespaces() -> None:
    """winprob_metrics accepts any object with the right attribute shape
    (e.g. NFL BacktestReport) — not just WinProbReport."""
    from types import SimpleNamespace

    rep = SimpleNamespace(
        season_reports=[
            SimpleNamespace(
                predictions=[
                    SimpleNamespace(predicted_win_prob=0.9, home_won=True),
                    SimpleNamespace(predicted_win_prob=0.1, home_won=False),
                ]
            )
        ]
    )
    metrics = winprob_metrics(rep)
    assert metrics["hit_rate"] == 1.0
