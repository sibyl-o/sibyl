"""Contract-v2 invariant: return[t+1] == Σ w[t]·asset_return[t+1] (gross).
Runs the REAL reference sleeve against a tiny synthetic parquet panel; skipped
on hosts without Rscript+nanoparquet (gmk runners have both)."""

import math
import shutil
import subprocess
from pathlib import Path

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
    import pandas as pd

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


def test_reference_sleeve_weights_reconcile(tmp_path):
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir)
    out = tmp_path / "returns.jsonl"
    wout = tmp_path / "weights.jsonl"
    proc = subprocess.run(
        [
            "Rscript",
            str(R_DIR / "reference_xsec_reversal.R"),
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
        timeout=300,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": __import__("os").environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]

    from sibyl.research.r_strategy_runner import load_weights
    from sibyl.research.strategy_tournament import _load_returns

    returns = _load_returns(str(out))
    weights = load_weights(str(wout))
    assert weights, "reference sleeve must emit weights under --weights-out"

    # Rebuild asset returns from the panel and verify Σ w[t]·r[t+1] == return[t+1].
    import json

    import pandas as pd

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
        if w is None:
            continue
        implied = 0.0
        for tick, wt in w.items():
            s = panel[tick]
            p_prev, p_cur = s.loc[t_prev], s.loc[t_cur]
            implied += wt * (p_cur / p_prev - 1.0)
        assert math.isclose(implied, ret_by_date[t_cur], rel_tol=1e-9, abs_tol=1e-12), (
            t_cur,
            implied,
            ret_by_date[t_cur],
        )
        checked += 1
    assert checked >= 20, "too few overlapping weight/return dates to trust the reconciliation"
    assert returns  # returns loaded fine through the standard reader too


@pytest.mark.parametrize("sleeve", ["null_equal_weight.R", "null_shuffled.R"])
def test_null_sleeves_smoke(tmp_path, sleeve):
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    # 25 tickers so the real production coverage floor (min_names = 20 in
    # rstrat_market_index) is satisfied — the nulls no longer override it.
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
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": __import__("os").environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100
