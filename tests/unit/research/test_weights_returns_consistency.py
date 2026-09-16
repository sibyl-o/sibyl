"""Contract-v2 invariant: return[t+1] == Σ w[t]·asset_return[t+1] (gross).
Runs the REAL reference sleeve against a tiny synthetic parquet panel; skipped
on hosts without Rscript+nanoparquet (gmk runners have both)."""

import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytestmark = [
    pytest.mark.skipif(shutil.which("Rscript") is None, reason="Rscript not on PATH"),
    # These tests run REAL R sleeve fits via subprocess with internal timeouts
    # of 120-300s; the 60s pytest-timeout ceiling sat BELOW them, so on a
    # contended runner (e.g. cores shared with an RSI null run) a legitimate
    # MSGARCH fit blew the pytest ceiling before its own subprocess limit —
    # the only red on three consecutive main-tip runs (2026-08-14/15). The
    # pytest ceiling must dominate the largest internal allowance.
    pytest.mark.timeout(360),
]

R_DIR = Path(__file__).resolve().parents[3] / "r_strategies"


def _write_panel(data_dir: Path, n_tickers: int = 5) -> None:
    """n_tickers x 260 business days of deterministic OHLCV parquet.

    Default of 5 keeps the reference-sleeve reconciliation test's fixture
    byte-identical in behavior; the null-sleeve smoke test passes 25 so the
    real production coverage floor (min_names = 20 in rstrat_market_index)
    is satisfied.
    """
    dates = pd.bdate_range("2025-06-02", periods=260)
    tickers = [f"T{i:02d}" for i in range(n_tickers)]
    for i, tick in enumerate(tickers):
        base = 100.0 + 10 * i
        close = [base * (1 + 0.001 * ((j * (i + 3)) % 7 - 3)) for j in range(len(dates))]
        df = pd.DataFrame(
            {
                "date": dates,
                "open": close,
                "high": [c * 1.01 for c in close],
                "low": [c * 0.99 for c in close],
                "close": close,
                "volume": [1e6] * len(dates),
                "vwap": close,
            }
        )
        df.to_parquet(data_dir / f"{tick}.parquet", index=False)


def _write_garch_panel(data_dir: Path, n_tickers: int = 25) -> None:
    """900-business-day, fat-tailed-random-return OHLCV panel (wave-2 P1 T7).

    `tail_damped_vol_target.R`'s GARCH-t fit needs a window ending t-1 of at
    least GARCH_WINDOW_FLOOR=252 index-return bars before it ever emits a
    non-flat exposure -- the shared `_write_panel`'s 260-bar deterministic
    sawtooth fixture crosses that floor only in its LAST ~6 bars (avail=253 at
    the final refit) and its near-periodic, near-zero-variance return series
    fits a Student-t degrees-of-freedom estimate around 2.1 there (this
    sleeve's NU_FLOOR=4 gate then keeps it flat for the entire panel -- a real
    but unhelpful-for-reconciliation-testing consequence of that fixture's
    shape, not a sleeve defect). This dedicated fixture instead uses a fixed-
    seed NumPy Generator to draw genuinely fat-tailed (Student-t df=5 common
    factor + df=8 idiosyncratic noise) daily returns over a 900-bar span, so
    the GARCH_WINDOW_FLOOR is crossed with ~630 panel bars still remaining and
    the fitted nu_hat lands in a realistic 5-12 range (see the T7 report for
    the empirical trace) -- comfortably both above NU_FLOOR (non-flat days to
    reconcile) and, for the pre-floor prefix, deterministically flat (a pure
    position-count comparison, not a numeric fit, so that count is stable
    across platforms/BLAS builds).
    """
    n_periods = 900
    dates = pd.bdate_range("2023-01-03", periods=n_periods)
    rng = np.random.default_rng(20260724)
    tickers = [f"T{i:02d}" for i in range(n_tickers)]
    common = rng.standard_t(df=5, size=n_periods) * 0.006
    for i, tick in enumerate(tickers):
        idio = rng.standard_t(df=8, size=n_periods) * 0.010
        ret = 0.4 * common + idio
        ret[0] = 0.0
        close = 100.0 * (1 + 10 * i / 100) * np.cumprod(1 + ret)
        df = pd.DataFrame(
            {
                "date": dates,
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": [1e6] * n_periods,
                "vwap": close,
            }
        )
        df.to_parquet(data_dir / f"{tick}.parquet", index=False)


def _run_sleeve_and_reconcile(
    tmp_path: Path,
    sleeve: str,
    *,
    n_tickers: int = 5,
    as_of: str = "2026-06-01",
    min_checked: int = 20,
    panel_writer=_write_panel,
) -> tuple[int, int]:
    """Shared reconciliation runner (factored out of the original
    reference-sleeve test, wave-2 P1 T5): invoke `sleeve` with --weights-out
    on a synthetic panel and assert Σ w[t]·r[t+1] == return[t+1] (gross,
    1e-9 rel) over every overlapping weight/return date. Used by both xsec
    and timing (long_only, rstrat_scaled_ew_book) sleeves alike — per the
    plan's Global Constraints, timing sleeves reconcile via this SAME full
    parametrization, no index-based or 1-asset shortcut. Returns a tuple
    (checked, flat_checked) where `checked` is the number of non-flat dates
    reconciled and `flat_checked` is the number of flat days (empty weights ⇒
    return must be exactly 0) explicitly asserted. Callers assert their own
    confidence floor via `min_checked` on `checked` alone. `panel_writer`
    defaults to the shared `_write_panel` fixture; a sleeve whose signal needs
    a materially different panel shape (e.g. `tail_damped_vol_target.R`'s
    GARCH_WINDOW_FLOOR — see `_write_garch_panel`) passes its own writer
    rather than hand-rolling a second copy of this reconciliation runner."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    panel_writer(data_dir, n_tickers=n_tickers)
    out = tmp_path / "returns.jsonl"
    wout = tmp_path / "weights.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / sleeve),
            "--as-of",
            as_of,
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
            "--weights-out",
            str(wout),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]

    from sibyl.research.r_strategy_runner import load_weights
    from sibyl.research.strategy_tournament import _load_returns

    returns = _load_returns(str(out))
    weights = load_weights(str(wout))
    assert weights, f"{sleeve} must emit weights under --weights-out"

    # Rebuild asset returns from the panel and verify Σ w[t]·r[t+1] == return[t+1].
    ret_rows = [json.loads(ln) for ln in out.read_text().splitlines() if ln.strip()]
    ret_by_date = {r["date"]: r["return"] for r in ret_rows}
    panel = {
        f.stem: pd.read_parquet(f).set_index("date")["close"] for f in data_dir.glob("*.parquet")
    }
    wd = dict(weights)
    dates = sorted(ret_by_date)
    checked = 0
    flat_checked = 0
    for t_prev, t_cur in zip(dates, dates[1:]):
        w = wd.get(t_prev)
        # If key is absent entirely, skip (reference-sleeve convention).
        if w is None:
            continue
        # If key is present but empty dict (flat day), assert return is exactly 0.
        if w == {}:
            assert math.isclose(ret_by_date[t_cur], 0.0, abs_tol=1e-12), (
                sleeve,
                t_cur,
                ret_by_date[t_cur],
                "empty book must earn exactly 0",
            )
            flat_checked += 1
            continue
        # Non-empty weights: reconcile Σ w[t]·r[t+1] == return[t+1].
        implied = 0.0
        for tick, wt in w.items():
            s = panel[tick]
            p_prev, p_cur = s.loc[t_prev], s.loc[t_cur]
            implied += wt * (p_cur / p_prev - 1.0)
        assert math.isclose(implied, ret_by_date[t_cur], rel_tol=1e-9, abs_tol=1e-12), (
            sleeve,
            t_cur,
            implied,
            ret_by_date[t_cur],
        )
        checked += 1
    assert checked >= min_checked, (
        f"{sleeve}: too few overlapping weight/return dates to trust the reconciliation"
    )
    assert returns  # returns loaded fine through the standard reader too
    return checked, flat_checked


def test_reference_sleeve_weights_reconcile(tmp_path):
    checked, flat_checked = _run_sleeve_and_reconcile(
        tmp_path, "reference_xsec_reversal.R", n_tickers=5
    )
    assert checked >= 1  # reference sleeve should have at least one non-flat date


def test_range_vol_timing_weights_reconcile(tmp_path):
    """range_vol_timing.R (wave-2 P1 T5) — the FIRST sleeve on the
    rstrat_scaled_ew_book (T4) scaffold. A long_only timing sleeve reconciles
    via the SAME full Σw·r == return parametrization as the xsec reference
    sleeve (no index-based/1-asset shortcut — the book comes from THIS
    script's own rstrat_panel, never rstrat_market_index). Synthetic run has
    92 flat days (empty weights) that must earn exactly 0 return."""
    checked, flat_checked = _run_sleeve_and_reconcile(tmp_path, "range_vol_timing.R", n_tickers=25)
    assert checked >= 20
    assert flat_checked > 0, "Timing sleeve should have at least one flat day in the synthetic run"


def _write_trending_panel(data_dir: Path, n_tickers: int = 25) -> None:
    """A rising panel exercises non-flat SSA holdings after origin normalization."""
    _write_panel(data_dir, n_tickers=n_tickers)
    price_columns = ["open", "high", "low", "close", "vwap"]
    for path in data_dir.glob("*.parquet"):
        frame = pd.read_parquet(path)
        trend = np.exp(0.002 * np.arange(len(frame)))
        frame[price_columns] = frame[price_columns].mul(trend, axis=0)
        frame.to_parquet(path, index=False)


def test_ssa_trend_weights_reconcile(tmp_path):
    """ssa_trend.R (wave-2 P1 T6) — SSA (Rssa) trend-slope timing on the
    rstrat_scaled_ew_book scaffold, exercising both the small-panel
    window-shrink fallback (early refits, avail < 252) AND the production
    252-bar/L=126 SSA window (reachable near the end of the synthetic
    ~260-bar panel). The fixture includes upward drift so the rebased SSA
    actually invests: a periodic zero-drift panel can correctly stay flat.
    Retain the non-flat reconciliation floor instead of allowing a cash-only
    run to pass an accounting test."""
    checked, _flat_checked = _run_sleeve_and_reconcile(
        tmp_path, "ssa_trend.R", n_tickers=25, panel_writer=_write_trending_panel
    )
    assert checked >= 20


def test_tail_damped_vol_target_weights_reconcile(tmp_path):
    """tail_damped_vol_target.R (wave-2 P1 T7) — rugarch GARCH-t vol target
    damped by conditional tail thickness, on the rstrat_scaled_ew_book
    scaffold. Uses the dedicated `_write_garch_panel` fixture (NOT the shared
    `_write_panel`): on the shared 260-bar deterministic-sawtooth fixture this
    sleeve's GARCH_WINDOW_FLOOR=252 is reached only in the panel's last ~6
    bars, and that fixture's near-periodic, near-zero-variance return series
    fits a Student-t nu_hat around 2.1 there — below this sleeve's NU_FLOOR=4
    gate, so it stays flat for the ENTIRE panel on that fixture (0 non-flat
    dates; verified empirically, see the T7 report). The dedicated fixture's
    900 bars of fat-tailed random returns cross the floor with ~630 panel
    bars still remaining and fit nu_hat in a realistic 5-12 range, giving 635
    non-flat and 252 flat (pre-floor, deterministic position-count) dates in
    this run."""
    checked, flat_checked = _run_sleeve_and_reconcile(
        tmp_path,
        "tail_damped_vol_target.R",
        n_tickers=25,
        panel_writer=_write_garch_panel,
    )
    assert checked >= 20
    assert flat_checked > 0, "Pre-floor (avail < GARCH_WINDOW_FLOOR) dates should be flat"


def test_msgarch_regime_weights_reconcile(tmp_path):
    """msgarch_regime.R (wave-2 P1 T8) — 2-regime MS-GARCH (MSGARCH) low-vol-
    regime-probability x momentum timing on the rstrat_scaled_ew_book
    scaffold. Reuses the `_write_garch_panel` fixture (T7's dedicated fixture
    mechanism, per the plan) rather than a third divergent copy: this
    sleeve's MSGARCH_WINDOW_FLOOR=378 needs the same long, fat-tailed-return
    panel shape T7's GARCH_WINDOW_FLOOR=252 needed (the shared 260-bar
    sawtooth fixture never even reaches 378 bars). On this fixture the floor
    is crossed with several hundred panel bars remaining, giving both a
    flat prefix (avail < 378, before any refit converges) and a substantial
    non-flat suffix once MS-GARCH refits start succeeding."""
    checked, flat_checked = _run_sleeve_and_reconcile(
        tmp_path,
        "msgarch_regime.R",
        n_tickers=25,
        panel_writer=_write_garch_panel,
    )
    assert checked >= 20
    assert flat_checked > 0, "Pre-floor (avail < MSGARCH_WINDOW_FLOOR) dates should be flat"


def test_emd_multiscale_weights_reconcile(tmp_path):
    """emd_multiscale.R (wave-2 P1 T9) — EMD (`EMD::emd`) trend extraction
    (residue + last/lowest-frequency IMF) timing on the rstrat_scaled_ew_book
    scaffold. Uses the SHARED 260-bar `_write_panel` fixture (not a dedicated
    one, unlike T7/T8's GARCH fixtures) — this sleeve's EMD_WINDOW_FLOOR=126
    is reached well inside the shared panel's 260 dates (like ssa_trend.R/T6),
    and is NOT all-flat there (verified empirically: 131 non-flat / 127 flat
    weight-rows across 258 written dates on this fixture), so the shared
    panel is sufficient per the plan's guidance and no divergent fixture copy
    is needed. Only every REFIT_EVERY=21-bar decision date is ever in the
    small-panel-fallback branch here (260 dates never reaches the 504-bar
    production window), so this test exercises the fallback path exclusively
    — the production-window branch is gmk/real-cache territory."""
    checked, flat_checked = _run_sleeve_and_reconcile(tmp_path, "emd_multiscale.R", n_tickers=25)
    assert checked >= 20
    assert flat_checked > 0, "Timing sleeve should have at least one flat day in the synthetic run"


def test_ica_residual_xsec_smoke(tmp_path):
    """ica_residual_xsec.R (wave-2 P1 T10) -- fastICA-cleaned cross-sectional
    residual reversal, the wave's FIRST neutral-book (xsec) sleeve. NOT added
    to the shared `test_wave2_sleeves_smoke` parametrization below: that test
    hardcodes the shared `_write_panel(..., n_tickers=25)` fixture, but this
    sleeve's MIN_SURVIVORS = 30 complete-case floor can never be met with only
    25 tickers in the universe -- every refit would fail the floor, `frozen`
    would stay NULL for the entire panel, and (per this sleeve's
    reference-sleeve SKIP idiom -- no synthesized flat-0 row, unlike the
    scaled-EW timing sleeves) ZERO rows would ever be written, failing the
    shared smoke test's `> 100 lines` assertion for a reason that has nothing
    to do with a real sleeve defect. This dedicated smoke test instead uses a
    40-ticker panel (`_write_panel` already accepts `n_tickers` -- no fixture
    extension needed), comfortably above the 30-survivor floor."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir, n_tickers=40)
    out = tmp_path / "r.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "ica_residual_xsec.R"),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100


def test_ica_residual_xsec_weights_reconcile(tmp_path):
    """ica_residual_xsec.R (wave-2 P1 T10) -- fastICA cross-sectional residual
    reversal on a dedicated 40-ticker fixture (same reasoning as the smoke
    test above: the shared 25-ticker fixture caps survivors at 25, below this
    sleeve's MIN_SURVIVORS = 30 floor, which would make every window
    untradeable -- "honest" per the plan's own callout, not a fixture that
    happens to work). On this 40-ticker/260-bar deterministic-sawtooth panel
    (no missing bars anywhere) every refit's complete-case check finds all 40
    names survive (40 >= 30), so the MIN_SURVIVORS floor is never the
    binding constraint here; empirically this run reconciles 132 non-flat
    decision dates out of 133 possible (first_i=127..260), byte-identical
    across two full-script invocations (determinism verified separately, see
    the T10 report) -- the ONE non-reconciled date is a degenerate
    (near-zero cross-sectional residual spread) skip, not a failure. Unlike
    the scaled-EW timing sleeves, this sleeve's SKIPPED dates are never
    written at all (reference-sleeve idiom) so `flat_checked` is expected to
    be 0 on this fixture -- not asserted, only noted."""
    checked, flat_checked = _run_sleeve_and_reconcile(
        tmp_path, "ica_residual_xsec.R", n_tickers=40, min_checked=100
    )
    assert checked >= 100
    assert flat_checked == 0  # this fixture has no missing bars; observed empirically


def test_dtw_pattern_smoke(tmp_path):
    """dtw_pattern.R (wave-2 P1 T11) -- DTW k-NN pattern continuation, the
    wave's per-NAME analog to ica_residual_xsec.R's per-FACTOR-BASIS xsec
    entrant (no shared cross-sectional basis fit here -- every name's
    forecast is entirely self-contained pattern-matching against its OWN
    history). Plain --out invocation (no --weights-out) exercises the
    contract-v1-compatible backward path. This sleeve passed the panel-
    mandated microbench gate BEFORE any of its code was written (see the T11
    report): 0.06 sec/refit-date on 100 names x ~97 historical windows each
    via bulk proxy::dist(method="dtw_basic"), extrapolated to ~30 sec at the
    real ~1500-bar/~500-rebalance-date production cache -- far under the
    1200s gate, no shrink-and-rebench needed."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir, n_tickers=25)
    out = tmp_path / "r.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "dtw_pattern.R"),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100


def test_dtw_pattern_weights_reconcile(tmp_path):
    """dtw_pattern.R (wave-2 P1 T11) -- k=25 nearest-neighbor DTW continuation
    on the SHARED 25-ticker fixture (sufficient for a per-name method --
    unlike ica_residual_xsec's fastICA fit, there is no cross-name
    complete-case floor to satisfy). Weights are recomputed every
    REFIT_EVERY=5 bars but CARRIED and re-emitted EVERY day between refits
    (daily weights.jsonl lines, per the plan) -- this reconciliation
    therefore checks the Sigma w*r == return identity on every one of those
    daily rows, not just the 1-in-5 refit days. Empirically on this fixture:
    189 non-flat checked dates (once each name's own history accumulates >=
    MIN_NEIGHBORS=10 valid stride-5 candidates, around refit position i=70)
    and 44 flat dates (the initial thin-neighbor-pool period, i=25..69,
    where EVERY name's forecast is the same 0 "no signal" floor value -- an
    all-identical cross-section, hence a degenerate/zero-gross book, i.e.
    still a VALID flat period per the contract, not a defect)."""
    checked, flat_checked = _run_sleeve_and_reconcile(
        tmp_path, "dtw_pattern.R", n_tickers=25, min_checked=150
    )
    assert checked >= 150
    assert flat_checked > 0, "Thin-neighbor-pool prefix should be flat on this fixture"


def test_dtw_pattern_lookahead_boundary():
    """dtw_pattern.R (wave-2 P1 T11 review) -- pins the e_max/look-ahead
    arithmetic WITHOUT running R: reads the committed source and asserts (a)
    MIN_GAP_BARS == FORECAST_HORIZON, the invariant that makes
    `e_max = i - MIN_GAP_BARS` exclude exactly the candidate windows whose
    own +FORECAST_HORIZON-bar forward target is still unrealized at decision
    position i (PIT: e + FORECAST_HORIZON <= i requires e <= i - MIN_GAP_BARS
    only when MIN_GAP_BARS == FORECAST_HORIZON -- see the header's own
    derivation), and (b) the literal `e_max <- i - MIN_GAP_BARS` line is
    still present verbatim. Cheap textual pin -- a refactor that decouples
    the two constants or rewrites the e_max line changes PIT behavior and
    must fail loudly here, not silently in a numeric fit."""
    src = (R_DIR / "dtw_pattern.R").read_text()

    def _const(name: str) -> int:
        m = re.search(rf"^{name}\s*<-\s*(\d+)L?\b", src, re.MULTILINE)
        assert m, f"could not find constant {name} in dtw_pattern.R"
        return int(m.group(1))

    query_len = _const("QUERY_LEN")
    min_gap_bars = _const("MIN_GAP_BARS")
    forecast_horizon = _const("FORECAST_HORIZON")
    assert query_len == 20
    assert min_gap_bars == 5
    assert forecast_horizon == 5
    assert min_gap_bars == forecast_horizon, (
        "MIN_GAP_BARS must equal FORECAST_HORIZON for e_max = i - MIN_GAP_BARS "
        "to exclude exactly the unrealized-forward-return candidate windows"
    )
    assert "e_max <- i - MIN_GAP_BARS" in src, (
        "the look-ahead-fix line's exact form changed -- re-verify the PIT "
        "derivation in the header before updating this pin"
    )


def _write_panel_with_thin_name(
    data_dir: Path, n_full: int = 15, thin_ticker: str = "THIN", thin_bars: int = 55
) -> str:
    """15 full-history (260-bar) tickers via the shared `_write_panel` writer,
    plus one additional ticker whose parquet has data ONLY in the trailing
    `thin_bars` business days (reviewer's T11 adversarial fixture -- a thin
    name's parquet simply has fewer rows; everything else about its OHLCV
    shape follows `_write_panel`'s own formula). `thin_bars=55` clears
    dtw_pattern.R's own MIN_HISTORY_FLOOR=30-return floor (so the name is
    never dropped pre-ranking) while staying far short of the ~504-bar
    lookback needed to ever accumulate MIN_NEIGHBORS=10 valid stride-5
    candidates -- this name's own forecast is structurally thin-pool for
    the sleeve's ENTIRE run once its query becomes computable. Returns the
    thin ticker's name."""
    _write_panel(data_dir, n_tickers=n_full)
    dates_full = pd.bdate_range("2025-06-02", periods=260)
    dates_thin = dates_full[-thin_bars:]
    i = n_full  # continue the same base-price/shape formula, next free index
    base = 100.0 + 10 * i
    close_full = [base * (1 + 0.001 * ((j * (i + 3)) % 7 - 3)) for j in range(len(dates_full))]
    close = close_full[-thin_bars:]
    df = pd.DataFrame(
        {
            "date": dates_thin,
            "open": close,
            "high": [c * 1.01 for c in close],
            "low": [c * 0.99 for c in close],
            "close": close,
            "volume": [1e6] * len(dates_thin),
            "vwap": close,
        }
    )
    df.to_parquet(data_dir / f"{thin_ticker}.parquet", index=False)
    return thin_ticker


def test_dtw_pattern_thin_name_untraded(tmp_path):
    """dtw_pattern.R (wave-2 P1 T11 review, CRITICAL fix) -- reproduces the
    reviewer's adversarial fixture: 15 full-history names + 1 thin name whose
    own history never accumulates MIN_NEIGHBORS=10 valid DTW candidates. Pre-
    fix, `dtw_forecast_one` returned a literal finite `0` for the thin name --
    a real cross-sectional entry that `rstrat_neutralize_weights` demeaned
    against, hidden an active (non-zero) position onto a name with no actual
    view (measured -11% of gross in the reviewer's fixture). Post-fix it
    returns NA_real_, which `rstrat_neutralize_weights` excludes from both the
    mean and the gross before force-zeroing its weight -- so the thin name
    must NEVER carry a nonzero weight in any emitted book: either force-
    zeroed (present, weight == 0.0) or entirely absent from that day's dict,
    both acceptable per the exclusion contract."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    thin_ticker = _write_panel_with_thin_name(data_dir, n_full=15)
    out = tmp_path / "returns.jsonl"
    wout = tmp_path / "weights.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "dtw_pattern.R"),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
            "--weights-out",
            str(wout),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]

    from sibyl.research.r_strategy_runner import load_weights

    weights = load_weights(str(wout))
    assert weights, "dtw_pattern.R must emit weights under --weights-out"

    seen_thin = False
    for d_t, w in weights:
        if thin_ticker in w:
            seen_thin = True
            assert w[thin_ticker] == 0.0, (
                thin_ticker,
                d_t,
                w[thin_ticker],
                "thin-pool name must never carry a nonzero weight -- a finite "
                "fabricated forecast would enter the demean step and hand a "
                "no-view name an active position (T11 review)",
            )
    assert seen_thin, (
        "thin ticker never appeared in any emitted book -- fixture did not "
        "exercise the thin-pool boundary at all"
    )


def test_edm_nonlinear_weights_reconcile(tmp_path):
    """edm_nonlinear.R (wave-2 P1 T13) -- rEDM simplex-projection nonlinear
    forecast timing on the rstrat_scaled_ew_book scaffold. Uses the SHARED
    260-bar `_write_panel` fixture (like ssa_trend.R/emd_multiscale.R) --
    this sleeve's EDM_WINDOW_FLOOR=126 is reached well inside the shared
    panel's 260 dates, and is NOT all-flat there (verified empirically: 37
    non-flat / 221 flat weight-rows across 258 written dates on this
    fixture), so the shared panel is sufficient per the plan's guidance and
    no dedicated fixture is needed. Only the small-panel-fallback E-search
    window is ever exercised on 260 bars (the 504-bar production window is
    gmk/real-cache territory, same limitation as ssa_trend.R/T6 and
    emd_multiscale.R/T9's shared-fixture notes)."""
    checked, flat_checked = _run_sleeve_and_reconcile(tmp_path, "edm_nonlinear.R", n_tickers=25)
    assert checked >= 20
    assert flat_checked > 0, "Timing sleeve should have at least one flat day in the synthetic run"


def test_edm_tau_backward_only():
    """edm_nonlinear.R (wave-2 P1 T13, pre-merge panel review) -- direct proof
    that rEDM's `tau = -1` Simplex embedding never reads forward in time, the
    leak class edm_nonlinear.R's own `stopifnot(pos_boundary <= pos_min)` /
    `stopifnot(pos_boundary < target_min)` PIT assertions CANNOT see (those
    only pin index ARITHMETIC on the sleeve's own anchor/lib bookkeeping --
    they say nothing about whether rEDM's internal embedding or neighbor
    search actually honors the `lib=`/`tau=` boundaries it's told). Builds a
    ~200-row synthetic series directly (no panel/parquet fixture -- this is
    an rEDM-library-behavior proof, not a sleeve-invocation test) and calls
    `rEDM::Simplex` with the sleeve's own parametrization (E=3, tau=-1, Tp=1,
    `lib = "1 150"`).

    Note on `pred`: the plan's `pred "160 160"` is a single-point range, which
    this rEDM build (1.15.4) rejects outright ("prediction start 160 exceeds
    end 160" -- verified empirically). `pred = "160 161"` is the minimal valid
    range that still isolates ONE forecast: with `Tp = 1` the output's `time`
    column is the TARGET time (anchor + Tp), so `time == 161` is exactly the
    anchor-160 forecast the plan intends -- verified empirically identical
    across several wider pred ranges that all include anchor 160.

    Test: compute that anchor-160 forecast once, then PERTURB rows 165:200
    (strictly after both the anchor (160) and its Tp=1 target (161), and
    strictly outside `lib = "1 150"`) by adding a huge constant, and recompute.
    If tau=-1 embeddings or the neighbor search ever read past the anchor (or
    past the lib boundary), the forecast would change. A `identical()`
    positive control (perturbing the anchor row itself, not committed here as
    a separate test -- verified manually during authoring) confirms this
    harness DOES detect a real change when one exists, so an unchanged result
    here is a meaningful backward-only proof, not a vacuously-passing no-op."""
    r_code = """
suppressMessages(library(rEDM))
set.seed(20260724)
n <- 200
x <- cumsum(rnorm(n, sd = 1)) + sin(seq_len(n) / 7)
df <- data.frame(time = seq_len(n), ret = x)

fc <- function(d) {
  sx <- rEDM::Simplex(dataFrame = d, lib = "1 150", pred = "160 161",
                       E = 3, tau = -1, Tp = 1, columns = "ret", target = "ret",
                       showPlot = FALSE)
  sx$Predictions[sx$time == 161]
}

before <- fc(df)

df_perturbed <- df
df_perturbed$ret[165:200] <- df_perturbed$ret[165:200] + 1e6
after <- fc(df_perturbed)

cat(sprintf("BEFORE=%.17g AFTER=%.17g\\n", before, after))
if (!identical(before, after)) {
  stop("LEAK: anchor-160 forecast changed after perturbing rows 165:200 (future of the pred anchor)")
}
cat("BACKWARD_ONLY_OK\\n")
"""
    proc = subprocess.run(
        ["Rscript", "-e", r_code],
        capture_output=True,
        text=True,
        timeout=60,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "BACKWARD_ONLY_OK" in proc.stdout


def test_amihud_illiquidity_xsec_smoke(tmp_path):
    """amihud_illiquidity_xsec.R (wave-2 P1 T14) -- Amihud (2002) illiquidity-
    premium cross-sectional tilt (base R, no specialist package), the wave's
    FOURTH xsec entrant. Plain --out invocation (no --weights-out) exercises
    the contract-v1-compatible backward path, mirroring dtw_pattern.R's own
    smoke test shape (a carried-book, REFIT_EVERY-cadence xsec sleeve, same
    structural family). Uses the SHARED 25-ticker `_write_panel` fixture --
    even with its constant `volume = 1e6` column, Amihud = |ret| / (close *
    volume) still varies cross-sectionally (close differs by ticker base
    price, and |ret| follows the fixture's own per-ticker sawtooth period), so
    the sleeve is NOT degenerate on this fixture (verified empirically: 196
    written rows, non-zero return variance, no exactly-flat day)."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir, n_tickers=25)
    out = tmp_path / "r.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "amihud_illiquidity_xsec.R"),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100


def test_amihud_illiquidity_xsec_weights_reconcile(tmp_path):
    """amihud_illiquidity_xsec.R (wave-2 P1 T14) -- rolling-63-bar Amihud
    illiquidity mean (window ending t-1, >= 42-of-63 valid-bar floor per
    name), cross-sectional zscore(log(amihud)), dollar-neutral book
    (`rstrat_neutralize_weights`) recomputed every REFIT_EVERY=21 bars and
    CARRIED + re-emitted EVERY day between refits (the T11 daily-emission
    convention `dtw_pattern.R` established). On the SHARED 25-ticker
    `_write_panel` fixture: 3 of the 25 tickers (T04/T11/T18, whose
    `(j*(i+3)) % 7` sawtooth term is identically 0 for every `j` because
    `i+3` is itself a multiple of 7 there) have a perfectly CONSTANT close
    price for the entire panel, i.e. `ret == 0` every bar, so their 63-bar
    Amihud mean is exactly 0 -- excluded every refit by the log-guard
    (`amihud > 0`), never by the `MIN_VALID_BARS` floor (all 63 bars are
    finite for them, just uniformly zero). Every refit's surviving
    cross-section is therefore 22 of 25 names. Empirically this run
    reconciles 195 of 196 possible decision/realization date pairs (the one
    unreconciled pair is the very first written return, whose decision date
    predates the first weights_list key) with ZERO flat days on this fixture
    (every refit clears the >= 2-survivor floor with room to spare) --
    `flat_checked` is observed but not asserted, since a future fixture change
    could legitimately introduce a flat refit."""
    checked, _flat_checked = _run_sleeve_and_reconcile(
        tmp_path, "amihud_illiquidity_xsec.R", n_tickers=25, min_checked=150
    )
    assert checked >= 150


def test_volume_price_confirm_smoke(tmp_path):
    """volume_price_confirm.R (wave-2 P1 T15) -- volume-confirmed momentum
    continuation (21-bar cumulative return x trailing-dollar-volume z-score
    confirm/fade), the wave's fourth new xsec entrant. Plain --out invocation
    (no --weights-out) exercises the contract-v1-compatible backward path,
    mirroring amihud_illiquidity_xsec.R's own smoke test shape (a carried-
    book, REFIT_EVERY-cadence xsec sleeve, same structural family). Uses the
    SHARED 25-ticker `_write_panel` fixture -- even with its constant
    `volume = 1e6` column, dollar volume = close * volume still varies
    cross-sectionally and over time (close differs by ticker base price and
    follows the fixture's own per-ticker 7-bar sawtooth period), so the
    sleeve is NOT degenerate on this fixture (verified empirically: 196
    written rows, non-zero return variance, no exactly-flat day)."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir, n_tickers=25)
    out = tmp_path / "r.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "volume_price_confirm.R"),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100


def test_volume_price_confirm_weights_reconcile(tmp_path):
    """volume_price_confirm.R (wave-2 P1 T15) -- per name, 21-bar cumulative
    return (t-22, t-1] x sign(trailing-21-bar dollar-volume mean vs that
    name's OWN trailing-63-bar dollar-volume mean/sd, both windows ending
    t-1): confirmed (z > 0) keeps the full momentum reading, unconfirmed
    (z <= 0) is faded at -0.5x. Dollar-neutral book
    (`rstrat_neutralize_weights`) recomputed every REFIT_EVERY=5 bars (the
    T11 `dtw_pattern.R` cadence, not T14's 21-bar cadence) and CARRIED +
    re-emitted EVERY day between refits. On the SHARED 25-ticker
    `_write_panel` fixture: the SAME 3 tickers (T04/T11/T18, whose
    `(j*(i+3)) % 7` sawtooth term is identically 0 for every `j` because
    `i+3` is itself a multiple of 7 there) have a perfectly CONSTANT close
    price for the entire panel, i.e. `ret == 0` and a perfectly constant
    dollar-volume series every bar -- their 63-bar dollar-volume sd is
    exactly 0, so `z` is non-finite (0/0 == NaN) and they are excluded every
    refit at the finite-z guard (never by the MIN_DV_VALID_BARS floor, since
    all 63 bars are finite for them, just uniformly constant). Every refit's
    surviving cross-section is therefore 22 of 25 names. Empirically this
    run reconciles 195 of 196 possible decision/realization date pairs (the
    one unreconciled pair is the very first written return, whose decision
    date predates the first weights_list key) with ZERO flat days on this
    fixture (every refit clears the >= 2-survivor floor with room to
    spare) -- `flat_checked` is observed but not asserted, since a future
    fixture change could legitimately introduce a flat refit. Verified
    byte-identical across two full-script invocations (determinism, no
    `rstrat_seed()` call in this sleeve)."""
    checked, _flat_checked = _run_sleeve_and_reconcile(
        tmp_path, "volume_price_confirm.R", n_tickers=25, min_checked=150
    )
    assert checked >= 150


def test_dollar_volume_reversal_smoke(tmp_path):
    """dollar_volume_reversal.R (wave-2 P1 T16) -- Campbell-Grossman-Wang
    high-volume reversal (literal `-ret_5d * dollar_vol_z_5d`), the wave's
    THIRD "meanrev"-theme entrant. Plain --out invocation (no --weights-out)
    exercises the contract-v1-compatible backward path, mirroring
    amihud_illiquidity_xsec.R's/volume_price_confirm.R's own smoke test shape
    (a base-R xsec-style sleeve on the SAME 25-ticker `_write_panel` fixture).
    Unlike T14/T15 this sleeve recomputes its book fresh EVERY day (no
    refit/carry cadence -- the plan's "daily rebalance" convention), so the
    row count is driven purely by FIRST_I = max(RET_WINDOW, DV_REF_WINDOW) =
    63, same floor as T14/T15. Even with the fixture's constant
    `volume = 1e6` column, dollar volume = close * volume still varies
    cross-sectionally and over time (close differs by ticker base price and
    follows the fixture's own per-ticker 7-bar sawtooth period), so the
    sleeve is NOT degenerate on this fixture (verified empirically: 196
    written rows, non-zero return variance, no exactly-flat day)."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir, n_tickers=25)
    out = tmp_path / "r.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "dollar_volume_reversal.R"),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100


def test_dollar_volume_reversal_weights_reconcile(tmp_path):
    """dollar_volume_reversal.R (wave-2 P1 T16) -- per name, the LITERAL
    Campbell-Grossman-Wang product `-ret_5d * z` (5-bar cumulative return
    over (t-6, t-1] times the trailing-5-bar dollar-volume mean vs that
    name's OWN trailing-63-bar dollar-volume mean/sd, both windows ending
    t-1) -- no confirm/fade branching and no sign-of-z gate, unlike T15's
    fixed -0.5x fade. Dollar-neutral book (`rstrat_neutralize_weights`)
    recomputed FRESH every day (the plan's "daily rebalance" convention --
    no REFIT_EVERY cadence, no carried state between days, unlike T14/T15).
    On the SHARED 25-ticker `_write_panel` fixture: the SAME 3 tickers
    (T04/T11/T18, whose `(j*(i+3)) % 7` sawtooth term is identically 0 for
    every `j` because `i+3` is itself a multiple of 7 there) have a perfectly
    CONSTANT close price for the entire panel, i.e. `ret == 0` and a
    perfectly constant dollar-volume series every bar -- their 63-bar
    dollar-volume sd is exactly 0, so `z` is non-finite (0/0 == NaN) and they
    are excluded every day at the finite-z guard (never by the
    MIN_DV_VALID_BARS floor, since all 63 bars are finite for them, just
    uniformly constant; nor by the MIN_RET_VALID_BARS floor, since ret_5d ==
    0 is itself finite). Every day's surviving cross-section is therefore 22
    of 25 names. Empirically this run reconciles 195 of 196 possible
    decision/realization date pairs (the one unreconciled pair is the very
    first written return, whose decision date predates the first
    weights_list key) with ZERO flat days on this fixture (every day clears
    the >= 2-survivor floor with room to spare) -- `flat_checked` is observed
    but not asserted, since a future fixture change could legitimately
    introduce a flat day. Verified byte-identical across two full-script
    invocations (determinism, no `rstrat_seed()` call in this sleeve)."""
    checked, _flat_checked = _run_sleeve_and_reconcile(
        tmp_path, "dollar_volume_reversal.R", n_tickers=25, min_checked=150
    )
    assert checked >= 150


def _write_panel_with_vwap_pressure(data_dir: Path, n_tickers: int = 25) -> None:
    """Same OHLCV shape as the shared `_write_panel` fixture, but `vwap !=
    close` -- `_write_panel`'s own `vwap == close` makes `vwap_pressure.R`'s
    per-bar pressure `(close-vwap)/vwap` identically 0.0 for EVERY name at
    EVERY bar, which degenerates the cross-sectional zscore step (a constant
    input has `sd == 0`, so every refit fails the sleeve's `sdv > 0` guard and
    every date is ABSENT per this sleeve's own convention) -- i.e. the shared
    fixture gives this sleeve ZERO output rows, testing nothing (noted in the
    T17 plan itself). `vwap_j = close_j * (1 + 0.002 * sin(2*pi*(j + 3*i)/17))`
    is a deterministic, seeded-free per-bar (`j`)/per-ticker (`i`) sinusoidal
    dislocation: DENSE (every bar differs from close, not just occasionally),
    small (+-0.2%, realistic relative to typical intraday vwap/close spreads),
    and varies by ticker index too so the cross-section is genuinely dispersed
    at any single date (not just over time for one name) -- no random draw
    anywhere."""
    dates = pd.bdate_range("2025-06-02", periods=260)
    tickers = [f"T{i:02d}" for i in range(n_tickers)]
    for i, tick in enumerate(tickers):
        base = 100.0 + 10 * i
        close = [base * (1 + 0.001 * ((j * (i + 3)) % 7 - 3)) for j in range(len(dates))]
        vwap = [
            c * (1 + 0.002 * math.sin(2 * math.pi * (j + 3 * i) / 17)) for j, c in enumerate(close)
        ]
        df = pd.DataFrame(
            {
                "date": dates,
                "open": close,
                "high": [c * 1.01 for c in close],
                "low": [c * 0.99 for c in close],
                "close": close,
                "volume": [1e6] * len(dates),
                "vwap": vwap,
            }
        )
        df.to_parquet(data_dir / f"{tick}.parquet", index=False)


def test_vwap_pressure_smoke(tmp_path):
    """vwap_pressure.R (wave-2 P1 T17, the wave's LAST sleeve) -- per-bar
    `(close-vwap)/vwap` continuation, the wave's FIFTH xsec entrant. Plain
    --out invocation (no --weights-out) exercises the contract-v1-compatible
    backward path, mirroring the other base-R xsec sleeves' own smoke test
    shape. Uses the DEDICATED `_write_panel_with_vwap_pressure` fixture (NOT
    the shared `_write_panel`, whose `vwap == close` would degenerate this
    sleeve to zero rows -- see that fixture's own docstring), so the sleeve is
    genuinely non-degenerate here (verified empirically: 196 written rows,
    non-zero return variance, no exactly-flat day, all 25 names surviving
    every refit's 100%-coverage vwap)."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel_with_vwap_pressure(data_dir, n_tickers=25)
    out = tmp_path / "r.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "vwap_pressure.R"),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100


def test_vwap_pressure_weights_reconcile(tmp_path):
    """vwap_pressure.R (wave-2 P1 T17) -- per name, cross-sectional zscore of
    the trailing 5-bar mean pressure `(close-vwap)/vwap` (window ending t-1)
    over names clearing a >=80%-of-63-bar finite-and-positive vwap coverage
    floor (vwap<=0 treated as missing). Dollar-neutral book
    (`rstrat_neutralize_weights`) recomputed every REFIT_EVERY=5 bars (the
    T11/T15 cadence) and CARRIED + re-emitted EVERY day between refits. On the
    dedicated `_write_panel_with_vwap_pressure` fixture (100% vwap coverage
    for every name, every bar) every refit's surviving cross-section is all 25
    names (well above MIN_SURVIVORS=20), so this run reconciles all 196
    possible decision/realization date pairs with ZERO absent days on this
    fixture (`flat_checked` is expected to be 0 -- unlike the T14/T15/T16
    empty-book convention, an absent day here contributes NEITHER a weights
    row NOR a return row, so there is nothing for `flat_checked`'s
    empty-dict-equals-0 check to ever match against on a fixture with no
    coverage shortfall). Verified byte-identical across two full-script
    invocations (determinism, no `rstrat_seed()` call in this sleeve)."""
    checked, flat_checked = _run_sleeve_and_reconcile(
        tmp_path,
        "vwap_pressure.R",
        n_tickers=25,
        min_checked=150,
        panel_writer=_write_panel_with_vwap_pressure,
    )
    assert checked >= 150
    assert flat_checked == 0  # absent-day convention: no fixture coverage shortfall here


def _write_panel_with_zero_vwap_name(
    data_dir: Path, n_good: int = 25, zero_ticker: str = "ZVWAP", n_valid_tail: int = 10
) -> str:
    """`_write_panel_with_vwap_pressure`'s `n_good` full-vwap-coverage names,
    plus one additional ticker whose vwap is EXACTLY 0.0 for all but its
    trailing `n_valid_tail` bars -- the Polygon zero-vwap case the plan
    explicitly flags ("vwap <= 0 treated as missing"). Since 0.0 fails the
    `vwap > 0` guard, this ticker's own trailing-63-bar coverage-window
    valid-bar count never exceeds `n_valid_tail` (=10, far under
    MIN_VWAP_VALID_BARS=51-of-63) on ANY window across this 260-bar panel, so
    it must NEVER clear the 63-bar coverage gate and must NEVER appear in any
    emitted weights entry, at any refit, for the sleeve's entire run. Returns
    the zero-vwap ticker's name."""
    _write_panel_with_vwap_pressure(data_dir, n_tickers=n_good)
    dates = pd.bdate_range("2025-06-02", periods=260)
    i = n_good
    base = 100.0 + 10 * i
    close = [base * (1 + 0.001 * ((j * (i + 3)) % 7 - 3)) for j in range(len(dates))]
    vwap_full = [
        c * (1 + 0.002 * math.sin(2 * math.pi * (j + 3 * i) / 17)) for j, c in enumerate(close)
    ]
    vwap = [0.0] * (len(dates) - n_valid_tail) + vwap_full[-n_valid_tail:]
    df = pd.DataFrame(
        {
            "date": dates,
            "open": close,
            "high": [c * 1.01 for c in close],
            "low": [c * 0.99 for c in close],
            "close": close,
            "volume": [1e6] * len(dates),
            "vwap": vwap,
        }
    )
    df.to_parquet(data_dir / f"{zero_ticker}.parquet", index=False)
    return zero_ticker


def test_vwap_pressure_coverage_guard(tmp_path):
    """vwap_pressure.R (wave-2 P1 T17, CRITICAL coverage-guard test) --
    reproduces the plan-flagged "Polygon rows may carry a literal 0.0 vwap"
    case: one ticker (`ZVWAP`) whose vwap is 0.0 for all but its trailing 10
    bars, mixed into an otherwise fully-vwap-covered 25-name universe. Because
    0.0 fails the sleeve's `vwap > 0` guard (treated as missing, not a valid
    degenerate reference level), `ZVWAP` can never clear the >=80%-of-63-bar
    coverage floor and must NEVER appear in any emitted weights entry --
    neither with a nonzero weight NOR force-zeroed at 0.0 (unlike
    `dtw_pattern.R`'s thin-name convention, this sleeve EXCLUDES a
    coverage-gate failure from the cross-section entirely rather than
    including it at a forced-zero weight, since it never even reaches
    `rstrat_neutralize_weights`)."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    zero_ticker = _write_panel_with_zero_vwap_name(data_dir, n_good=25)
    out = tmp_path / "returns.jsonl"
    wout = tmp_path / "weights.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "vwap_pressure.R"),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
            "--weights-out",
            str(wout),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]

    from sibyl.research.r_strategy_runner import load_weights

    weights = load_weights(str(wout))
    assert weights, "vwap_pressure.R must emit weights under --weights-out"

    for d_t, w in weights:
        assert zero_ticker not in w, (
            zero_ticker,
            d_t,
            w.get(zero_ticker),
            "a name failing the 63-bar vwap-coverage floor must never appear in an "
            "emitted book at all (excluded pre-signal, not force-zeroed)",
        )


@pytest.mark.parametrize(
    "sleeve",
    [
        "null_equal_weight.R",
        "null_shuffled.R",
        "range_vol_timing.R",
        "ssa_trend.R",
        "tail_damped_vol_target.R",
        "msgarch_regime.R",
        "emd_multiscale.R",
        "edm_nonlinear.R",
    ],
)
def test_wave2_sleeves_smoke(tmp_path, sleeve):
    """Basic invocation-contract smoke test: exit 0, non-empty >100-row
    returns file. Covers both the frozen nulls and wave-2 P1+ strategy
    sleeves (starting with range_vol_timing.R, T5) that need the production
    coverage floor — extend this parametrization with each new sleeve."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    # 25 tickers so the real production coverage floor (min_names = 20 in
    # rstrat_market_index) is satisfied — neither the nulls nor the timing
    # sleeves override it.
    _write_panel(data_dir, n_tickers=25)
    out = tmp_path / "r.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / sleeve),
            "--as-of",
            "2026-06-01",
            "--data-dir",
            str(data_dir),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100
