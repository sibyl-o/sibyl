"""VaR/CVaR backtest battery — Kupiec, Christoffersen, ES, closed-form χ² p-values."""

from __future__ import annotations

import pytest

from sibyl.risk.var_backtest import (
    Forecast,
    _chi2_sf_df1,
    _chi2_sf_df2,
    _classify,
    backtest_var,
    christoffersen_independence,
    es_exceedance_ratio,
    historical_var_es,
    kupiec_pof,
    rolling_forecasts,
)

# ── closed-form χ² survival functions ────────────────────────────────


def test_chi2_sf_known_critical_values():
    assert _chi2_sf_df1(0.0) == 1.0
    assert _chi2_sf_df2(0.0) == 1.0
    assert _chi2_sf_df1(3.8415) == pytest.approx(0.05, abs=1e-3)  # χ²₁ 95% crit
    assert _chi2_sf_df2(5.9915) == pytest.approx(0.05, abs=1e-3)  # χ²₂ 95% crit
    assert _chi2_sf_df1(6.635) == pytest.approx(0.01, abs=1e-3)  # χ²₁ 99% crit


# ── historical_var_es (matches PortfolioRiskAnalyzer convention) ──────


def test_historical_var_es_percentile_convention():
    rets = [-0.05, -0.03, -0.02, -0.01] + [0.01] * 16  # n=20
    var, es = historical_var_es(rets, 0.95)
    # VaR idx = int((20-1)*0.05) = 0 → sorted[0] = -0.05 → VaR = 0.05.
    assert var == pytest.approx(0.05)
    # ES cut = max(1, int(20*0.05)) = 1 → mean(sorted[:1]) = -0.05 → ES = 0.05.
    assert es == pytest.approx(0.05)


def test_es_never_below_var():
    var, es = historical_var_es([-0.1, -0.08, -0.05, 0.0, 0.01, 0.02], 0.95)
    assert es >= var


def test_empty_window_is_zero():
    assert historical_var_es([], 0.95) == (0.0, 0.0)


# ── Kupiec POF (hand-computed) ───────────────────────────────────────


def test_kupiec_perfect_calibration_zero_lr():
    lr, p = kupiec_pof(100, 5, 0.05)  # observed rate 0.05 == nominal
    assert lr == pytest.approx(0.0, abs=1e-9)
    assert p > 0.99


def test_kupiec_zero_breaches_rejects():
    # x=0, n=100, p=0.05: LR = -2·100·ln(0.95) = 10.2587 → reject (too conservative).
    lr, p = kupiec_pof(100, 0, 0.05)
    assert lr == pytest.approx(10.2587, abs=1e-3)
    assert p < 0.05


def test_kupiec_too_many_breaches_rejects():
    lr, p = kupiec_pof(100, 20, 0.05)  # 20% breaches vs 5% nominal
    assert lr > 3.8415  # exceeds χ²₁ 95% crit
    assert p < 0.05


# ── Christoffersen independence ──────────────────────────────────────


def test_christoffersen_no_breaches_is_inert():
    assert christoffersen_independence([False] * 20) == (0.0, 1.0)


def test_christoffersen_clustered_exceeds_spread():
    # Same breach count (5), clustered vs evenly spread → clustering rejects harder.
    clustered = [True] * 5 + [False] * 35
    spread = ([True] + [False] * 7) * 5
    lr_clustered, _ = christoffersen_independence(clustered)
    lr_spread, _ = christoffersen_independence(spread)
    assert lr_clustered > lr_spread


# ── ES exceedance ratio ──────────────────────────────────────────────


def test_es_exceedance_ratio_two_x_when_loss_double_es():
    fs = [
        Forecast(var=0.04, es=0.05, realized=-0.10),  # breach; loss 0.10 = 2× ES
        Forecast(var=0.04, es=0.05, realized=0.01),  # no breach
    ]
    assert es_exceedance_ratio(fs) == pytest.approx(2.0)


def test_es_exceedance_ratio_none_without_breaches():
    assert es_exceedance_ratio([Forecast(var=0.04, es=0.05, realized=0.01)]) is None


# ── rolling_forecasts + backtest_var ─────────────────────────────────


def test_rolling_forecasts_no_lookahead_count():
    fs = rolling_forecasts([0.01] * 100, confidence=0.95, window=60)
    assert len(fs) == 40  # t = 60..99
    # Each realized is returns[t]; forecast built from the trailing window only.
    assert all(f.realized == 0.01 for f in fs)


def test_backtest_insufficient_data_verdict():
    rep = backtest_var([0.01] * 50, confidence=0.95, window=20, min_forecasts=40)
    assert rep.n_obs == 30
    assert rep.verdict == "INSUFFICIENT_DATA"


def test_backtest_miscalibrated_clustered_breaches():
    # 60 tiny-positive days then 60 loss days. The VaR lags the regime change, so the
    # breaches all land in a cluster right at the break (then VaR catches up). Even
    # though the breach COUNT is ~nominal, the CLUSTERING makes conditional coverage
    # reject via the independence test — exactly the failure Christoffersen catches
    # (a VaR that passes coverage but ignores the vol regime is still broken).
    returns = [0.001] * 60 + [-0.01] * 60
    rep = backtest_var(returns, confidence=0.95, window=60, min_forecasts=30)
    assert rep.n_obs == 60
    assert rep.verdict == "MISCALIBRATED"
    assert rep.cc_p < 0.05
    assert rep.christoffersen_p < 0.05  # clustering is the driver here


def test_backtest_validates_confidence_and_window():
    with pytest.raises(ValueError, match="confidence"):
        backtest_var([0.0] * 10, confidence=1.5)
    with pytest.raises(ValueError, match="window"):
        backtest_var([0.0] * 10, window=1)


# ── _classify (verdict logic incl. ES gating) ────────────────────────


def _cls(**kw):
    base = dict(
        n_obs=60, min_forecasts=30, cc_p=0.9, es_ratio=1.0, n_breaches=10, es_ratio_threshold=1.5
    )
    base.update(kw)
    return _classify(**base)


def test_classify_insufficient_data():
    assert _cls(n_obs=20, min_forecasts=30) == "INSUFFICIENT_DATA"


def test_classify_coverage_rejection():
    assert _cls(cc_p=0.01) == "MISCALIBRATED"


def test_classify_es_underestimate_flips_verdict():
    # Coverage passes (cc_p high) but ES badly under-states the tail with enough
    # breaches → MISCALIBRATED via the ES gate (the failure coverage alone misses).
    assert _cls(cc_p=0.9, es_ratio=2.0, n_breaches=8) == "MISCALIBRATED"


def test_classify_es_underestimate_ignored_below_breach_floor():
    # Same high ES ratio but too few breaches → noise → stays OK.
    assert _cls(cc_p=0.9, es_ratio=2.0, n_breaches=3) == "OK"


def test_classify_all_clear_is_ok():
    assert _cls(cc_p=0.9, es_ratio=1.0, n_breaches=8) == "OK"
    assert _cls(es_ratio=None) == "OK"  # no breaches → no ES signal


def test_summary_line_shape():
    rep = backtest_var([0.001] * 60 + [-0.01] * 60, confidence=0.95, window=60)
    line = rep.summary_line()
    assert line.startswith("var_backtest=MISCALIBRATED conf=0.95 window=60 n=60")
    assert "kupiec_p=" in line and "es_ratio=" in line


def test_payload_below_window_insufficient_full_shape():
    import json

    from sibyl.risk.var_backtest import var_backtest_payload

    # fewer returns than the window → zero forecasts → INSUFFICIENT_DATA, not a crash
    payload = var_backtest_payload(
        [0.001] * 10, confidence=0.95, window=60, generated_at="2026-07-13T05:35:00+00:00"
    )
    assert payload["verdict"] == "INSUFFICIENT_DATA"
    assert payload["n_returns"] == 10
    assert payload["n_obs"] == 0
    assert "reason" in payload
    assert payload["generated_at"] == "2026-07-13T05:35:00+00:00"
    # SAME flat shape as a scored payload (report fields present) + JSON-serializable
    assert "kupiec_p" in payload and "cc_p" in payload and "summary_line" in payload
    json.dumps(payload, default=float)


def test_payload_middle_band_below_min_forecasts_no_crash():
    import json

    from sibyl.risk.var_backtest import var_backtest_payload

    # window < len < window + min_forecasts: 70 returns, window 60 → 10 forecasts < 30.
    # The old `len <= window` guard missed this band; must still be INSUFFICIENT_DATA,
    # not a crash or a misleading OK/MISCALIBRATED verdict.
    payload = var_backtest_payload(
        [0.001] * 70,
        confidence=0.95,
        window=60,
        min_forecasts=30,
        generated_at="2026-07-13T05:35:00+00:00",
    )
    assert payload["verdict"] == "INSUFFICIENT_DATA"
    assert payload["n_obs"] == 10  # 70 - 60 forecasts, below min_forecasts=30
    assert "reason" in payload
    json.dumps(payload, default=float)


def test_payload_scored_flattens_report():
    from sibyl.risk.var_backtest import var_backtest_payload

    payload = var_backtest_payload(
        [0.001] * 60 + [-0.01] * 60,
        confidence=0.95,
        window=60,
        generated_at="2026-07-13T05:35:00+00:00",
    )
    assert payload["verdict"] in {"OK", "MISCALIBRATED", "INSUFFICIENT_DATA"}
    assert payload["n_obs"] == 60
    assert "kupiec_p" in payload and "cc_p" in payload and "es_ratio" in payload
    assert payload["summary_line"].startswith("var_backtest=")
    # JSON-serializable (the driver writes it verbatim)
    import json

    json.dumps(payload)
