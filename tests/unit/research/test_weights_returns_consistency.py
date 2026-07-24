"""Contract-v2 invariant: return[t+1] == Σ w[t]·asset_return[t+1] (gross).
Runs the REAL reference sleeve against a tiny synthetic parquet panel; skipped
on hosts without Rscript+nanoparquet (gmk runners have both)."""

import json
import math
import os
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

pytestmark = pytest.mark.skipif(shutil.which("Rscript") is None, reason="Rscript not on PATH")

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


def _run_sleeve_and_reconcile(
    tmp_path: Path,
    sleeve: str,
    *,
    n_tickers: int = 5,
    as_of: str = "2026-06-01",
    min_checked: int = 20,
) -> int:
    """Shared reconciliation runner (factored out of the original
    reference-sleeve test, wave-2 P1 T5): invoke `sleeve` with --weights-out
    on a synthetic panel and assert Σ w[t]·r[t+1] == return[t+1] (gross,
    1e-9 rel) over every overlapping weight/return date. Used by both xsec
    and timing (long_only, rstrat_scaled_ew_book) sleeves alike — per the
    plan's Global Constraints, timing sleeves reconcile via this SAME full
    parametrization, no index-based or 1-asset shortcut. Returns the number
    of dates actually checked (callers assert their own confidence floor via
    `min_checked`)."""
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir, n_tickers=n_tickers)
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
    for t_prev, t_cur in zip(dates, dates[1:]):
        w = wd.get(t_prev)
        if not w:
            continue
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
    return checked


def test_reference_sleeve_weights_reconcile(tmp_path):
    _run_sleeve_and_reconcile(tmp_path, "reference_xsec_reversal.R", n_tickers=5)


def test_range_vol_timing_weights_reconcile(tmp_path):
    """range_vol_timing.R (wave-2 P1 T5) — the FIRST sleeve on the
    rstrat_scaled_ew_book (T4) scaffold. A long_only timing sleeve reconciles
    via the SAME full Σw·r == return parametrization as the xsec reference
    sleeve (no index-based/1-asset shortcut — the book comes from THIS
    script's own rstrat_panel, never rstrat_market_index)."""
    checked = _run_sleeve_and_reconcile(tmp_path, "range_vol_timing.R", n_tickers=25)
    assert checked >= 20


@pytest.mark.parametrize("sleeve", ["null_equal_weight.R", "null_shuffled.R", "range_vol_timing.R"])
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
