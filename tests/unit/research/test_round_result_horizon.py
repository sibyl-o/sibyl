"""RoundResult.label_horizon_days is optional + backward-compatible."""

from __future__ import annotations

from sibyl.research.tournament import RoundResult


def test_label_horizon_defaults_none():
    r = RoundResult(
        challenger_name="c", round_at="2026-01-01", ic=0.1, n_observations=100, n_tickers=100
    )
    assert r.label_horizon_days is None


def test_legacy_rows_load_without_field():
    raw = {
        "challenger_name": "c",
        "round_at": "2026-01-01",
        "ic": 0.1,
        "n_observations": 100,
        "n_tickers": 100,
    }
    r = RoundResult(**{k: raw[k] for k in raw if k in RoundResult.__dataclass_fields__})
    assert r.label_horizon_days is None


def test_field_roundtrips():
    r = RoundResult(
        challenger_name="c",
        round_at="2026-01-01",
        ic=0.1,
        n_observations=100,
        n_tickers=100,
        label_horizon_days=252,
    )
    assert r.label_horizon_days == 252
