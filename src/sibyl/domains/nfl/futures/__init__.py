"""NFL futures prediction subsystem.

Provides Monte Carlo season simulation for pricing NFL futures contracts
(Super Bowl winner, conference champions, division winners, win totals).

Key modules:
    ratings    — Elo power ratings from historical game results
    simulator  — Monte Carlo season simulator
    model      — NFLFuturesModel wrapping simulator as PredictionModel
"""
