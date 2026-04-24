#!/usr/bin/env python3
"""End-to-end backtest: edge scanner -> vol_arb -> simulated Deribit fills.

Research-only (per ADR-002). Simulates signals that the production
``edge_scanner_service.py`` would emit, feeds them into a simplified
vol_arb model (IV vs RV gap), and generates simulated Deribit fills
for BTC-PERPETUAL and ETH-PERPETUAL over the last 90 days of available
data. The OCaml ``vol_arb`` strategy is not directly callable from Python,
so a simplified Python surrogate is used and documented in the output
markdown.

PnL on the BTC/ETH perps is compared against a Kalshi-directional signal
proxy (same dates, same IV gap, but settled as a binary outcome) so the
output can answer: should Deribit be a live venue in Q3?

Outputs:
  - data/validation/deribit_backtest.parquet
  - docs/decisions/deribit_signal_backtest_{date}.md

Graceful failure:
  - If OHLCV parquets are missing, exits 0 with clear message.
  - If IV parquets are missing, falls back to a rolling-RV proxy and
    emits a WARNING in the markdown summary.

Usage:
    uv run python scripts/deribit_signal_backtest.py
    uv run python scripts/deribit_signal_backtest.py --days 60 --assets BTC
"""

from __future__ import annotations

import argparse
import logging
import math
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("deribit_backtest")


REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_PARQUET = REPO_ROOT / "data" / "validation" / "deribit_backtest.parquet"
OUTPUT_MD_DIR = REPO_ROOT / "docs" / "decisions"
DEFAULT_ASSETS = ["BTC", "ETH"]
DEFAULT_DAYS = 90


# ---------------------------------------------------------------------------
# Simplified vol_arb surrogate
# ---------------------------------------------------------------------------
# The OCaml `ocaml/lib/trading/vol_arb.ml` strategy trades the spread between
# implied vol and realized vol: when IV >> RV, sell options / take short vol
# exposure (or on a perp proxy, fade the move); when RV >> IV, buy vol.
#
# Surrogate rule (documented simplification):
#   signal = sign(RV - IV)
#   size   = tanh(|RV - IV| / threshold)  in [0, 1]
#   pnl    = signal * next_period_return  (on perp, before fees)
# ---------------------------------------------------------------------------


@dataclass
class BacktestRow:
    asset: str
    date: str
    spot: float
    iv: float
    rv: float
    signal: int  # +1 long vol, -1 short vol
    size: float  # [0, 1]
    next_return: float
    pnl_bps: float
    kalshi_hit: int  # 1 if sign(signal) matched binary outcome, 0 otherwise
    kalshi_pnl_bps: float


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------


def _load_ohlcv(data_dir: Path, asset: str) -> Any:
    import pandas as pd

    path = data_dir / f"{asset}_1d.parquet"
    if not path.exists():
        logger.warning("OHLCV parquet missing: %s", path)
        return None
    try:
        df = pd.read_parquet(path)
    except Exception as exc:
        logger.warning("Failed to read %s: %s", path, exc)
        return None

    date_col = "timestamp" if "timestamp" in df.columns else "date"
    price_col = "close" if "close" in df.columns else "price"
    df[date_col] = pd.to_datetime(df[date_col], utc=True, errors="coerce")
    df = df.dropna(subset=[date_col]).sort_values(date_col).reset_index(drop=True)
    df = df.rename(columns={date_col: "timestamp", price_col: "close"})
    return df


def _load_iv(data_dir: Path, asset: str) -> Any:
    import pandas as pd

    path = data_dir / f"{asset}_iv.parquet"
    if not path.exists():
        logger.info("IV parquet missing for %s: %s", asset, path)
        return None
    try:
        df = pd.read_parquet(path)
    except Exception as exc:
        logger.warning("Failed to read %s: %s", path, exc)
        return None

    date_col = "timestamp" if "timestamp" in df.columns else "date"
    df[date_col] = pd.to_datetime(df[date_col], utc=True, errors="coerce")
    df = df.dropna(subset=[date_col])
    # Some IV parquets store percent (e.g. 47.5), normalize to decimal fraction
    iv_col = "vol" if "vol" in df.columns else "iv"
    if iv_col not in df.columns:
        return None
    df = df.rename(columns={date_col: "timestamp", iv_col: "iv"})
    if df["iv"].median() > 5.0:
        df["iv"] = df["iv"] / 100.0
    return df.sort_values("timestamp").reset_index(drop=True)


def _rolling_rv(closes: list[float], window: int = 20) -> list[float]:
    """Annualized realized vol (rolling)."""
    if len(closes) < 2:
        return [0.0] * len(closes)
    rets: list[float] = [0.0]
    for i in range(1, len(closes)):
        prev = closes[i - 1]
        if prev <= 0:
            rets.append(0.0)
        else:
            rets.append(math.log(closes[i] / prev))
    rv: list[float] = []
    for i in range(len(rets)):
        start = max(0, i - window + 1)
        chunk = rets[start : i + 1]
        if len(chunk) < 2:
            rv.append(0.0)
        else:
            mean = sum(chunk) / len(chunk)
            var = sum((r - mean) ** 2 for r in chunk) / (len(chunk) - 1)
            rv.append(math.sqrt(var * 365.0) if var > 0 else 0.0)
    return rv


# ---------------------------------------------------------------------------
# Surrogate vol_arb + Kalshi proxy
# ---------------------------------------------------------------------------


def _daily_iv(iv_df: Any) -> dict[str, float]:
    """Collapse intraday IV to daily mean."""
    if iv_df is None:
        return {}
    out: dict[str, float] = {}
    import pandas as pd  # noqa: F401

    grouped = iv_df.groupby(iv_df["timestamp"].dt.strftime("%Y-%m-%d"))["iv"].mean()
    for date, v in grouped.items():
        if math.isfinite(v):
            out[str(date)] = float(v)
    return out


def _backtest_asset(
    asset: str,
    ohlcv: Any,
    iv_df: Any,
    days: int,
    iv_fallback_used: bool,
) -> list[BacktestRow]:
    if ohlcv is None or ohlcv.empty:
        return []

    # Cap the window to the IV series when available, so signals always
    # have IV context. Otherwise use the tail of OHLCV.
    if iv_df is not None and not iv_df.empty:
        end_ts = min(ohlcv["timestamp"].max(), iv_df["timestamp"].max())
    else:
        end_ts = ohlcv["timestamp"].max()
    start_ts = end_ts - timedelta(days=days + 30)  # buffer for RV window
    df = ohlcv[
        (ohlcv["timestamp"] >= start_ts) & (ohlcv["timestamp"] <= end_ts)
    ].copy().reset_index(drop=True)
    if df.empty:
        return []

    closes = df["close"].astype(float).tolist()
    rvs = _rolling_rv(closes, window=20)
    iv_by_date = _daily_iv(iv_df) if not iv_fallback_used else {}

    # IV fallback: use a longer-window RV * 1.1 as a synthetic IV proxy
    fallback_iv = _rolling_rv(closes, window=60) if iv_fallback_used else None

    rows: list[BacktestRow] = []
    # Use threshold = median |IV - RV| for tanh sizing
    gaps = []
    for i in range(len(df)):
        d = df["timestamp"].iloc[i].strftime("%Y-%m-%d")
        iv = iv_by_date.get(d, (fallback_iv[i] * 1.1) if fallback_iv else float("nan"))
        if not math.isfinite(iv):
            continue
        gaps.append(abs(rvs[i] - iv))
    thr = (sum(gaps) / len(gaps)) if gaps else 0.05

    # Only keep last `days` rows in output (anchored to our end_ts cap)
    cutoff = end_ts - timedelta(days=days)
    for i in range(len(df) - 1):
        ts = df["timestamp"].iloc[i]
        if ts < cutoff:
            continue
        d = ts.strftime("%Y-%m-%d")
        iv = iv_by_date.get(d, (fallback_iv[i] * 1.1) if fallback_iv else float("nan"))
        if not math.isfinite(iv):
            continue
        rv = rvs[i]
        if not math.isfinite(rv):
            continue

        gap = rv - iv
        signal = 1 if gap > 0 else (-1 if gap < 0 else 0)
        size = math.tanh(abs(gap) / max(1e-6, thr))

        prev_c = closes[i]
        next_c = closes[i + 1] if i + 1 < len(closes) else prev_c
        if prev_c <= 0:
            next_return = 0.0
        else:
            next_return = (next_c - prev_c) / prev_c

        pnl_bps = signal * size * next_return * 10000.0  # perp proxy

        # Kalshi binary-proxy: buy YES if signal > 0 else NO, fixed $0.10 edge
        # assumption -> pnl = edge_cents if outcome matches else -edge_cents.
        outcome_up = 1 if next_return > 0 else 0
        signal_dir_up = 1 if signal > 0 else 0
        kalshi_hit = int(outcome_up == signal_dir_up)
        edge_cents = 5.0  # synthetic edge
        kalshi_pnl_bps = (edge_cents if kalshi_hit else -edge_cents) * 100.0

        rows.append(
            BacktestRow(
                asset=asset,
                date=d,
                spot=prev_c,
                iv=iv,
                rv=rv,
                signal=signal,
                size=size,
                next_return=next_return,
                pnl_bps=pnl_bps,
                kalshi_hit=kalshi_hit,
                kalshi_pnl_bps=kalshi_pnl_bps,
            )
        )
    return rows


# ---------------------------------------------------------------------------
# Aggregator / output
# ---------------------------------------------------------------------------


def _summary_stats(rows: list[BacktestRow]) -> dict[str, Any]:
    if not rows:
        return {
            "n": 0,
            "total_pnl_bps": 0.0,
            "avg_pnl_bps": 0.0,
            "win_rate": 0.0,
            "kalshi_win_rate": 0.0,
            "kalshi_total_pnl_bps": 0.0,
        }
    n = len(rows)
    total = sum(r.pnl_bps for r in rows)
    wins = sum(1 for r in rows if r.pnl_bps > 0)
    k_wins = sum(r.kalshi_hit for r in rows)
    k_total = sum(r.kalshi_pnl_bps for r in rows)
    return {
        "n": n,
        "total_pnl_bps": total,
        "avg_pnl_bps": total / n,
        "win_rate": wins / n,
        "kalshi_win_rate": k_wins / n,
        "kalshi_total_pnl_bps": k_total,
    }


def _make_verdict(deribit: dict[str, Any], kalshi: dict[str, Any]) -> str:
    if deribit["n"] == 0:
        return "INSUFFICIENT_DATA"
    # Deribit beats Kalshi AND has positive absolute PnL -> promote
    if deribit["total_pnl_bps"] > 0 and deribit["total_pnl_bps"] > kalshi["total_pnl_bps"]:
        return "PROMOTE_TO_LIVE_Q3"
    if deribit["total_pnl_bps"] > 0 and deribit["win_rate"] > 0.52:
        return "EXTEND_PAPER_TRADING_Q3"
    return "DO_NOT_PROMOTE"


def run(
    assets: list[str],
    days: int,
    data_dir: Path,
    output_parquet: Path = OUTPUT_PARQUET,
    output_md_dir: Path = OUTPUT_MD_DIR,
) -> dict[str, Any]:
    import pandas as pd

    if not data_dir.exists():
        logger.error("Data dir does not exist: %s", data_dir)
        return {"status": "no_data_dir"}

    all_rows: list[BacktestRow] = []
    iv_fallback_used_any = False
    for asset in assets:
        ohlcv = _load_ohlcv(data_dir, asset)
        iv_df = _load_iv(data_dir, asset)
        iv_fallback_used = iv_df is None
        if iv_fallback_used:
            iv_fallback_used_any = True
            logger.warning(
                "No IV parquet for %s -- using rolling-RV*1.1 as synthetic IV", asset
            )
        rows = _backtest_asset(asset, ohlcv, iv_df, days, iv_fallback_used)
        logger.info("%s: %d rows", asset, len(rows))
        all_rows.extend(rows)

    # Per-asset + total summaries
    per_asset: dict[str, dict[str, Any]] = {}
    for asset in assets:
        asset_rows = [r for r in all_rows if r.asset == asset]
        per_asset[asset] = _summary_stats(asset_rows)

    total = _summary_stats(all_rows)
    kalshi_total = {
        "n": total["n"],
        "total_pnl_bps": total["kalshi_total_pnl_bps"],
        "avg_pnl_bps": (
            total["kalshi_total_pnl_bps"] / total["n"] if total["n"] else 0.0
        ),
        "win_rate": total["kalshi_win_rate"],
        "kalshi_total_pnl_bps": total["kalshi_total_pnl_bps"],
        "kalshi_win_rate": total["kalshi_win_rate"],
    }
    verdict = _make_verdict(total, kalshi_total)

    # Write parquet
    output_parquet.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(
        [
            {
                "asset": r.asset,
                "date": r.date,
                "spot": r.spot,
                "iv": r.iv,
                "rv": r.rv,
                "signal": r.signal,
                "size": r.size,
                "next_return": r.next_return,
                "pnl_bps": r.pnl_bps,
                "kalshi_hit": r.kalshi_hit,
                "kalshi_pnl_bps": r.kalshi_pnl_bps,
            }
            for r in all_rows
        ]
    )
    if df.empty:
        df = pd.DataFrame(
            columns=[
                "asset",
                "date",
                "spot",
                "iv",
                "rv",
                "signal",
                "size",
                "next_return",
                "pnl_bps",
                "kalshi_hit",
                "kalshi_pnl_bps",
            ]
        )
    df.to_parquet(output_parquet, index=False)
    logger.info("Wrote %s (%d rows)", output_parquet, len(df))

    # Write markdown
    output_md_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    md_path = output_md_dir / f"deribit_signal_backtest_{today}.md"
    lines: list[str] = []
    lines.append(f"# Deribit Signal Backtest ({today})")
    lines.append("")
    lines.append(
        "Research-only end-to-end validation (ADR-002). Simulates the "
        "`edge_scanner_service.py` -> OCaml `vol_arb` pipeline via a "
        "Python surrogate for the OCaml strategy."
    )
    lines.append("")
    lines.append("## Simplification note")
    lines.append("")
    lines.append(
        "The OCaml `ocaml/lib/trading/vol_arb.ml` strategy is not directly "
        "callable from Python. This backtest substitutes a Python surrogate:"
    )
    lines.append("")
    lines.append("```")
    lines.append("signal = sign(RV - IV)")
    lines.append("size   = tanh(|RV - IV| / median_gap)")
    lines.append("pnl    = signal * size * next_period_return  (perp proxy)")
    lines.append("```")
    lines.append("")
    if iv_fallback_used_any:
        lines.append(
            "> **WARNING**: IV data unavailable for at least one asset. "
            "Synthetic IV (60d rolling RV * 1.1) substituted. Verdict reliability "
            "is reduced accordingly."
        )
        lines.append("")
    lines.append("## Per-asset PnL")
    lines.append("")
    lines.append("| Asset | N | Total bps | Avg bps | Win% | Kalshi Win% | Kalshi bps |")
    lines.append("|-------|---|-----------|---------|------|-------------|------------|")
    for asset, s in per_asset.items():
        lines.append(
            f"| {asset}-PERPETUAL | {s['n']} | {s['total_pnl_bps']:.1f} | "
            f"{s['avg_pnl_bps']:.2f} | {s['win_rate'] * 100.0:.1f} | "
            f"{s['kalshi_win_rate'] * 100.0:.1f} | "
            f"{s['kalshi_total_pnl_bps']:.1f} |"
        )
    lines.append("")
    lines.append("## Totals")
    lines.append("")
    lines.append(
        f"- Deribit PnL: **{total['total_pnl_bps']:.1f} bps** across "
        f"{total['n']} obs, win rate **{total['win_rate'] * 100.0:.1f}%**"
    )
    lines.append(
        f"- Kalshi proxy PnL: **{total['kalshi_total_pnl_bps']:.1f} bps**, "
        f"win rate **{total['kalshi_win_rate'] * 100.0:.1f}%**"
    )
    lines.append("")
    lines.append("## Verdict")
    lines.append("")
    lines.append(f"**Should Deribit be a live venue in Q3?** `{verdict}`")
    lines.append("")
    if verdict == "PROMOTE_TO_LIVE_Q3":
        lines.append(
            "Deribit outperforms the Kalshi directional proxy on the same "
            "signal set. Recommend promoting to paper-live pilot in Q3."
        )
    elif verdict == "EXTEND_PAPER_TRADING_Q3":
        lines.append(
            "Deribit shows positive expectancy but does not clearly beat "
            "the Kalshi proxy. Recommend extending paper trading in Q3 with "
            "tighter fee accounting."
        )
    elif verdict == "INSUFFICIENT_DATA":
        lines.append(
            "Backtest produced no signals (likely missing OHLCV/IV data). "
            "Cannot issue a Q3 recommendation; resolve data gaps first."
        )
    else:
        lines.append(
            "Deribit does not beat the Kalshi proxy. Keep as research venue, "
            "do NOT promote in Q3."
        )
    lines.append("")
    lines.append(
        "Full per-row output: `data/validation/deribit_backtest.parquet`."
    )
    lines.append("")
    md_path.write_text("\n".join(lines))
    logger.info("Wrote %s", md_path)

    return {
        "status": "ok",
        "verdict": verdict,
        "output_parquet": str(output_parquet),
        "md_path": str(md_path),
        "n_rows": len(all_rows),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--assets", nargs="+", default=DEFAULT_ASSETS)
    parser.add_argument("--data-dir", type=Path, default=REPO_ROOT / "data" / "crypto")
    parser.add_argument("--output", type=Path, default=OUTPUT_PARQUET)
    args = parser.parse_args(argv)

    try:
        result = run(
            assets=args.assets,
            days=args.days,
            data_dir=args.data_dir,
            output_parquet=args.output,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Backtest failed: %s", exc, exc_info=True)
        return 1

    if result.get("status") != "ok":
        logger.warning("Backtest exited with status=%s", result.get("status"))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
