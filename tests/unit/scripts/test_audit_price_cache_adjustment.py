"""Tests for the price-cache split-adjustment auditor (wave-2 P1 T2).

Signature (panel-corrected, ALL FOUR legs required):
  (a) same-day close ratio within +/-1.5% of a dyadic split ratio
  (b) same-day volume ratio moves >=2x the INVERSE direction
  (c) no >=50% retrace of the move (log-space) within the next 3 bars
  (d) same-day dollar-volume ratio (close_t*vol_t)/(close_{t-1}*vol_{t-1})
      stays within [0.5, 2.0]

A bare ratio band both false-positives on real crashes (which have no reason
to double volume in lockstep) and false-negatives on odd-lot splits like 3:2
(ratio 2/3). Legs (a)-(c) alone are STILL not enough: an empirical run
against the real 455-ticker gmk cache turned up 16 signature hits under
(a)-(c), and ALL 16 were false positives — earnings/news crashes that land
near a dyadic ratio with elevated (but not $-volume-continuous) volume and
no bounce (e.g. TGT 2022-05-18: close ratio 0.751 ~= 3/4, volume 3.37x,
dollar-volume ratio 0.751*3.37 = 2.53x; SMCI 2024-10-30: close ratio 0.667
~= 2/3, volume 10.7x, dollar-volume ratio 0.667*10.7 = 7.2x). Leg (d) is the
fix: a genuine raw split keeps price x volume roughly continuous (~1x),
which both those crashes fail. These tests pin the exact four-leg contract
plus the retrace definition in `_max_retrace_fraction`.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

# scripts/ is not an importable package — load the audit module by path
# (mirrors tests/unit/scripts/test_retire_r_strategy.py).
_AUDIT = Path(__file__).resolve().parents[3] / "scripts" / "audit_price_cache_adjustment.py"
_spec = importlib.util.spec_from_file_location("audit_price_cache_adjustment", _AUDIT)
assert _spec and _spec.loader
audit_mod = importlib.util.module_from_spec(_spec)
# dataclasses(frozen=True) looks up sys.modules during decoration; the module
# must be registered before exec_module or Python 3.13 raises AttributeError
# (mirrors tests/unit/scripts/test_audit_cohort_horizon_encoding.py).
sys.modules["audit_price_cache_adjustment"] = audit_mod
_spec.loader.exec_module(audit_mod)


def _panel(
    dates: list[str], closes: list[float], volumes: list[float] | None = None
) -> pd.DataFrame:
    data = {"date": pd.to_datetime(dates), "close": closes}
    if volumes is not None:
        data["volume"] = volumes
    return pd.DataFrame(data)


def _dates(n: int, start: str = "2024-01-02") -> list[str]:
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start, periods=n)]


def test_clean_panel_with_genuine_crash_and_bounce_has_zero_signatures():
    """A -45% crash (ratio 0.55) isn't within tolerance of any dyadic split
    ratio (nearest is 1/2=0.5, a 10% relative miss) — leg (a) alone rules it
    out regardless of volume or the recovery. Flat days elsewhere must also
    produce nothing."""
    dates = _dates(12)
    closes = [100.0, 101.0, 99.0, 100.0, 55.0, 70.0, 85.0, 99.0, 100.0, 101.0, 99.0, 100.0]
    volumes = [1_000_000.0] * 12
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert result.signatures == []
    assert result.n_rows == 12


def test_fabricated_2_for_1_split_with_doubled_volume_and_no_retrace_is_flagged():
    """Price halves, volume exactly doubles (dollar-volume ratio == 1.0, the
    textbook raw-split continuity signature), no bounce within 3 bars ->
    exactly that date is flagged."""
    dates = _dates(8)
    closes = [100.0, 100.0, 50.0, 49.0, 51.0, 50.0, 49.5, 50.5]
    volumes = [
        1_000_000.0,
        1_000_000.0,
        2_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert [h.date for h in result.signatures] == [dates[2]]
    hit = result.signatures[0]
    assert hit.matched_split_ratio == pytest.approx(0.5)
    assert hit.close_ratio == pytest.approx(0.5)
    assert hit.volume_ratio == pytest.approx(2.0)
    assert hit.dollar_volume_ratio == pytest.approx(1.0)


def test_3_for_2_split_is_flagged_where_a_bare_ratio_band_would_miss_it():
    """3-for-2 split -> close ratio 2/3 (~0.667), a ratio band tuned around
    2:1/1:2 could plausibly miss this; the dyadic-set match must catch it.
    Volume 2.6x -> dollar-volume ratio (2/3)*2.6 = 1.733, comfortably inside
    the [0.5, 2.0] continuity band (leg (d) doesn't suppress a real split)."""
    dates = _dates(8)
    closes = [90.0, 90.0, 60.0, 61.0, 59.0, 60.0, 60.5, 59.5]
    volumes = [
        1_000_000.0,
        1_000_000.0,
        2_600_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert [h.date for h in result.signatures] == [dates[2]]
    hit = result.signatures[0]
    assert hit.matched_split_ratio == pytest.approx(2 / 3)
    assert hit.dollar_volume_ratio == pytest.approx(1.7333333, rel=1e-5)


def test_tgt_style_crash_near_dyadic_ratio_is_not_flagged():
    """Empirical false-positive #1 (live gmk cache, T2 finding): TGT
    2022-05-18 gap-down. Close ratio 0.751 (~= 3/4, within the +/-1.5%
    tolerance), volume 3.37x (clears the >=2x leg-(b) bar), no bounce within
    3 bars (clears leg (c)) -> legs (a)-(c) alone WOULD flag this. Dollar-
    volume ratio 0.751*3.37 = 2.53x is outside [0.5, 2.0] -> leg (d) must
    suppress it: this is a crash, not a split."""
    dates = _dates(8)
    closes = [100.0, 100.0, 75.1, 74.0, 73.0, 74.5, 74.0, 73.5]
    volumes = [
        1_000_000.0,
        1_000_000.0,
        3_370_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert result.signatures == []


def test_smci_style_crash_near_dyadic_ratio_is_not_flagged():
    """Empirical false-positive #2 (live gmk cache, T2 finding): SMCI
    2024-10-30 crash. Close ratio 0.667 (~= 2/3), volume 10.7x, no bounce ->
    legs (a)-(c) alone WOULD flag this. Dollar-volume ratio 0.667*10.7 =
    7.14x (~7.2x) is far outside [0.5, 2.0] -> leg (d) must suppress it."""
    dates = _dates(8)
    closes = [100.0, 100.0, 66.7, 65.0, 64.0, 65.0, 64.5, 64.0]
    volumes = [
        1_000_000.0,
        1_000_000.0,
        10_700_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert result.signatures == []


def test_2_for_1_price_drop_without_volume_inverse_is_not_flagged():
    """An earnings-gap-style -50% move with FLAT (not doubled) volume fails
    leg (b) -> must not be flagged, even though leg (a) matches exactly."""
    dates = _dates(8)
    closes = [100.0, 100.0, 50.0, 49.0, 51.0, 50.0, 49.5, 50.5]
    volumes = [
        1_000_000.0,
        1_000_000.0,
        1_050_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert result.signatures == []


def test_retrace_within_3_bars_suppresses_an_otherwise_matching_signature():
    """Legs (a)+(b) both hold (ratio 0.5, volume 2.5x) but the price bounces
    back to 75 two bars later — recovering more than 50% of the log-move
    (log(75/50) = 0.4055 vs the log-move magnitude log(100/50) = 0.6931,
    a 58.5% retrace) — so leg (c) must suppress the hit. This pins the exact
    `_max_retrace_fraction` definition."""
    dates = _dates(8)
    closes = [100.0, 100.0, 50.0, 51.0, 75.0, 74.0, 73.5, 74.5]
    volumes = [
        1_000_000.0,
        1_000_000.0,
        2_500_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert result.signatures == []


def test_retrace_fraction_boundary_values():
    """Direct unit check of `_max_retrace_fraction`'s formula: full round-trip
    scores 1.0, no movement scores 0.0, moving further away scores negative."""
    closes = [100.0, 50.0, 50.0, 100.0, 25.0]
    # i=1: close[0]=100 -> close[1]=50 (the "split"). Forward bars 2,3,4.
    frac = audit_mod._max_retrace_fraction(closes, 1, bars=3)
    # close[3] = 100 fully closes the gap back to close[0] -> frac == 1.0 there.
    assert frac == pytest.approx(1.0)

    closes_no_bounce = [100.0, 50.0, 50.0, 49.0, 48.0]
    frac_flat = audit_mod._max_retrace_fraction(closes_no_bounce, 1, bars=3)
    assert frac_flat == pytest.approx(0.0)

    closes_away = [100.0, 50.0, 25.0]
    frac_away = audit_mod._max_retrace_fraction(closes_away, 1, bars=3)
    assert frac_away < 0.0


def test_extreme_move_count_is_context_only_and_independent_of_signature():
    """A -60% move (ratio 0.4, outside [0.5, 2.0]) that matches no dyadic
    ratio is counted as an extreme move but never flagged as a signature."""
    dates = _dates(6)
    closes = [100.0, 100.0, 40.0, 41.0, 42.0, 43.0]
    volumes = [1_000_000.0] * 6
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert result.signatures == []
    assert result.extreme_move_count == 1


def test_missing_volume_column_never_flags_a_signature():
    """No volume column at all -> leg (b) can never be confirmed -> 0
    signatures regardless of how clean the ratio match is."""
    dates = _dates(6)
    closes = [100.0, 100.0, 50.0, 50.0, 50.0, 50.0]
    df = _panel(dates, closes, volumes=None)

    result = audit_mod.detect_split_signatures(df)

    assert result.signatures == []


def test_missing_required_column_raises():
    df = pd.DataFrame({"date": pd.to_datetime(_dates(3)), "volume": [1.0, 2.0, 3.0]})
    with pytest.raises(ValueError):
        audit_mod.detect_split_signatures(df)


def test_audit_data_dir_and_cli_report_flags_split_and_leaves_clean_ticker_alone(tmp_path, capsys):
    data_dir = tmp_path / "prices"
    data_dir.mkdir()

    dates = _dates(8)
    split_closes = [100.0, 100.0, 50.0, 49.0, 51.0, 50.0, 49.5, 50.5]
    split_volumes = [
        1_000_000.0,
        1_000_000.0,
        2_500_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    _panel(dates, split_closes, split_volumes).to_parquet(data_dir / "SPLTX.parquet")

    clean_closes = [100.0, 101.0, 100.0, 99.0, 100.0, 101.0, 100.0, 99.5]
    clean_volumes = [1_000_000.0] * 8
    _panel(dates, clean_closes, clean_volumes).to_parquet(data_dir / "CLEAN.parquet")

    results = audit_mod.audit_data_dir(str(data_dir))

    assert set(results) == {"SPLTX", "CLEAN"}
    assert [h.date for h in results["SPLTX"].signatures] == [dates[2]]
    assert results["CLEAN"].signatures == []

    report = audit_mod.format_report(results)
    assert "SPLTX" in report
    assert "1 split signature" in report
    assert "BLOCKED" in report

    import sys

    monkeypatch_argv = ["audit_price_cache_adjustment.py", "--data-dir", str(data_dir)]
    old_argv = sys.argv
    sys.argv = monkeypatch_argv
    try:
        exit_code = audit_mod.main()
    finally:
        sys.argv = old_argv

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "SPLTX" in captured.out
    assert "BLOCKED" in captured.out


def test_dollar_volume_ratio_exactly_two_is_flagged():
    """Leg (d) uses STRICT comparisons: dollar_volume_ratio < 0.5 OR > 2.0 flags
    as a crash (not a split). Exactly 2.0 is NOT strictly > 2.0, so it does NOT
    flag -> exactly 2.0 is INSIDE the accepted [0.5, 2.0] continuity band and
    should be flagged as a genuine split signature."""
    dates = _dates(8)
    closes = [100.0, 100.0, 50.0, 49.0, 48.0, 49.0, 48.0, 49.0]
    volumes = [
        1_000_000.0,
        1_000_000.0,
        4_000_000.0,  # ratio = 4.0, dollar_volume_ratio = 0.5 * 4.0 = 2.0
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert [h.date for h in result.signatures] == [dates[2]]
    hit = result.signatures[0]
    assert hit.dollar_volume_ratio == pytest.approx(2.0)


def test_dollar_volume_ratio_just_above_two_is_not_flagged():
    """Leg (d) uses STRICT comparisons: dollar_volume_ratio < 0.5 OR > 2.0 flags
    as a crash. Exactly 2.1 is strictly > 2.0, so it DOES flag as outside the
    continuity band -> should NOT be flagged as a split signature."""
    dates = _dates(8)
    closes = [100.0, 100.0, 50.0, 49.0, 48.0, 49.0, 48.0, 49.0]
    volumes = [
        1_000_000.0,
        1_000_000.0,
        4_200_000.0,  # ratio = 4.2, dollar_volume_ratio = 0.5 * 4.2 = 2.1
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    df = _panel(dates, closes, volumes)

    result = audit_mod.detect_split_signatures(df)

    assert result.signatures == []


def test_audit_data_dir_skips_unreadable_file_without_raising(tmp_path):
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    (data_dir / "BROKEN.parquet").write_text("not a real parquet file")

    dates = _dates(6)
    _panel(dates, [100.0] * 6, [1_000_000.0] * 6).to_parquet(data_dir / "OK.parquet")

    results = audit_mod.audit_data_dir(str(data_dir))

    assert set(results) == {"OK"}


def test_format_report_zero_signatures_reports_adjusted_and_unblocked(tmp_path, capsys):
    """When every ticker is clean (0 signatures, including the two crash-near-
    dyadic-ratio fixtures that used to false-positive under legs (a)-(c)),
    the VERDICT/GATE wording must say the cache looks ADJUSTED and the
    sleeves are UNBLOCKED — not the BLOCKED wording used for a real hit."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()

    dates = _dates(8)
    tgt_closes = [100.0, 100.0, 75.1, 74.0, 73.0, 74.5, 74.0, 73.5]
    tgt_volumes = [
        1_000_000.0,
        1_000_000.0,
        3_370_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
        1_000_000.0,
    ]
    _panel(dates, tgt_closes, tgt_volumes).to_parquet(data_dir / "TGTLIKE.parquet")

    clean_closes = [100.0, 101.0, 100.0, 99.0, 100.0, 101.0, 100.0, 99.5]
    clean_volumes = [1_000_000.0] * 8
    _panel(dates, clean_closes, clean_volumes).to_parquet(data_dir / "CLEAN.parquet")

    results = audit_mod.audit_data_dir(str(data_dir))
    assert results["TGTLIKE"].signatures == []
    assert results["CLEAN"].signatures == []

    report = audit_mod.format_report(results)
    assert "0 split signatures" in report
    assert "split-ADJUSTED" in report
    assert "UNBLOCKED" in report
    assert "sleeves BLOCKED" not in report

    import sys

    monkeypatch_argv = ["audit_price_cache_adjustment.py", "--data-dir", str(data_dir)]
    old_argv = sys.argv
    sys.argv = monkeypatch_argv
    try:
        exit_code = audit_mod.main()
    finally:
        sys.argv = old_argv

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "UNBLOCKED" in captured.out
    assert "sleeves BLOCKED" not in captured.out
