"""DSR n_observations is round-count-based, not ticker-count-sum."""

from __future__ import annotations

from sibyl.research.tournament import ChallengerSpec, EquityTournament, RoundResult

# Noisy IC series (mean≈0.05, std≈0.31, IC-IR≈0.16) — weak enough that
# DSR does NOT saturate at 1.0, so the n_observations value is load-bearing.
# Old code feeds sum(ticker_counts) = 50*6=300 vs 5000*6=30_000; those give
# DSR≈0.998 vs DSR≈1.0 (not equal). Corrected code feeds n_rounds=6 in both
# cases, so DSRs are identical.
_IC_SERIES = [0.35, -0.25, 0.40, -0.30, 0.20, -0.10]
_ROUND_DATES = [
    "2026-01-01",
    "2026-02-01",
    "2026-03-01",
    "2026-04-01",
    "2026-05-01",
    "2026-06-01",
]


def _seed(state_path, ticker_count: int) -> EquityTournament:
    t = EquityTournament(state_path=state_path)
    t.register_challenger(ChallengerSpec(name="c", parent_model_id="equities_v7"))
    for date, ic in zip(_ROUND_DATES, _IC_SERIES):
        t.record_round(
            RoundResult(
                challenger_name="c",
                round_at=date,
                ic=ic,
                n_observations=ticker_count,
                n_tickers=ticker_count,
                label_horizon_days=None,  # force the round-count fallback path
            )
        )
    return t


def test_ticker_count_no_longer_inflates_dsr(tmp_path):
    # Same IC series, 50 vs 5000 tickers/round. Old code (n = sum of ticker
    # counts) -> very different DSRs; corrected (n = round count) -> equal.
    lo = _seed(tmp_path / "lo.json", 50).compute_leaderboard()[0].deflated_sharpe
    hi = _seed(tmp_path / "hi.json", 5000).compute_leaderboard()[0].deflated_sharpe
    assert lo is not None and hi is not None
    assert abs(lo - hi) < 1e-9
