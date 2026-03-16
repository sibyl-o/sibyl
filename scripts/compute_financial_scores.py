#!/usr/bin/env python3
"""Compute Altman Z-Score and Piotroski F-Score from existing fundamentals.

Derives financial health scores from the fundamentals parquets that are
already ingested (443 tickers via FMP). These scores become features for
the equities model, filling the financial_scores slots that were previously
always NaN.

Altman Z-Score (1968):
    Z = 1.2×WC/TA + 1.4×RE/TA + 3.3×EBIT/TA + 0.6×MV/TL + 1.0×S/TA
    Approximated from available ratios:
    - WC/TA ≈ (current_ratio - 1) × (1/asset_turn) [working capital proxy]
    - EBIT/TA ≈ operating_margin × revenue_per_share / book_value_per_share
    - MV/TL = 1/debt_to_equity (inverse leverage)
    - S/TA ≈ revenue_per_share / book_value_per_share

Piotroski F-Score (2000):
    9 binary signals (0 or 1), sum = 0–9
    Profitability (4): ROA>0, CFO>0, ΔROA>0, accruals<0
    Leverage (3): Δleverage<0, Δcurrent_ratio>0, no dilution
    Operating (2): Δgross_margin>0, Δturnover>0

Usage:
    uv run python scripts/compute_financial_scores.py
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

DATA_DIR = Path("data/equities")
FUNDAMENTALS_DIR = DATA_DIR / "fundamentals"
OUTPUT_DIR = DATA_DIR / "financial_scores"


def compute_altman_z(row: pd.Series, prev_row: pd.Series | None) -> float:
    """Compute Altman Z-Score approximation from available ratios.

    Uses available fundamental ratios as proxies for Altman's original
    balance sheet items. This is an approximation — the original Z-Score
    requires raw balance sheet data (total assets, total liabilities,
    working capital, retained earnings, EBIT, market value, sales).

    Returns NaN if insufficient data.
    """
    current_ratio = _get(row, "current_ratio")
    debt_to_equity = _get(row, "debt_to_equity")
    operating_margin = _get(row, "operating_margin")
    roa = _get(row, "roa")
    revenue_per_share = _get(row, "revenue_per_share")
    book_value_per_share = _get(row, "book_value_per_share")

    # Need at least some core ratios
    if np.isnan(roa) or np.isnan(current_ratio):
        return float("nan")

    # Component 1: Working Capital / Total Assets (proxy)
    # WC/TA ≈ (CR - 1) × 0.3 (assumes ~30% of assets are current)
    wc_ta = (current_ratio - 1.0) * 0.3 if not np.isnan(current_ratio) else 0.0

    # Component 2: Retained Earnings / Total Assets
    # Proxy: ROA as a rough measure (RE/TA tracks cumulative profitability)
    re_ta = roa if not np.isnan(roa) else 0.0

    # Component 3: EBIT / Total Assets
    # Proxy: operating_margin × asset_turnover ≈ operating_margin × (rev/bvps × bvps/ta)
    if (
        not np.isnan(operating_margin)
        and not np.isnan(revenue_per_share)
        and not np.isnan(book_value_per_share)
    ):
        asset_turn = revenue_per_share / book_value_per_share if book_value_per_share > 0 else 0.0
        ebit_ta = operating_margin * asset_turn
    else:
        ebit_ta = roa * 1.3  # fallback: ROA × 1.3 ≈ EBIT/TA

    # Component 4: Market Value of Equity / Total Liabilities
    # Proxy: 1 / debt_to_equity (higher D/E = lower Z)
    if not np.isnan(debt_to_equity) and debt_to_equity > 0:
        mv_tl = 1.0 / debt_to_equity
    else:
        mv_tl = 2.0  # Default for low-debt companies

    # Component 5: Sales / Total Assets
    if (
        not np.isnan(revenue_per_share)
        and not np.isnan(book_value_per_share)
        and book_value_per_share > 0
    ):
        s_ta = revenue_per_share / book_value_per_share
    else:
        s_ta = 1.0  # Default

    z = 1.2 * wc_ta + 1.4 * re_ta + 3.3 * ebit_ta + 0.6 * mv_tl + 1.0 * s_ta
    return float(z)


def compute_piotroski_f(row: pd.Series, prev_row: pd.Series | None) -> float:
    """Compute Piotroski F-Score (0-9) from fundamental ratios.

    Returns NaN if insufficient data for any signals.
    """
    roa = _get(row, "roa")
    fcf_yield = _get(row, "fcf_yield")
    current_ratio = _get(row, "current_ratio")
    debt_to_equity = _get(row, "debt_to_equity")
    gross_margin = _get(row, "gross_margin")
    revenue_growth_yoy = _get(row, "revenue_growth_yoy")

    if np.isnan(roa):
        return float("nan")

    score = 0

    # --- Profitability (4 signals) ---
    # 1. ROA > 0
    if roa > 0:
        score += 1

    # 2. Operating cash flow > 0 (proxy: FCF yield > 0)
    if not np.isnan(fcf_yield) and fcf_yield > 0:
        score += 1
    elif np.isnan(fcf_yield) and roa > 0:
        score += 1  # Fallback: positive ROA suggests positive CFO

    # 3. ΔROA > 0 (improving profitability)
    if prev_row is not None:
        prev_roa = _get(prev_row, "roa")
        if not np.isnan(prev_roa) and roa > prev_roa:
            score += 1
    else:
        # Without previous period, give benefit of doubt if ROA positive
        if roa > 0.05:
            score += 1

    # 4. Accruals < ROA (quality of earnings: cash > accrual)
    if not np.isnan(fcf_yield) and fcf_yield > roa:
        score += 1  # CFO > net income → good quality

    # --- Leverage / Liquidity (3 signals) ---
    # 5. Decreasing leverage
    if prev_row is not None:
        prev_de = _get(prev_row, "debt_to_equity")
        if not np.isnan(debt_to_equity) and not np.isnan(prev_de):
            if debt_to_equity < prev_de:
                score += 1
        elif np.isnan(debt_to_equity):
            score += 1  # No debt → good
    else:
        if not np.isnan(debt_to_equity) and debt_to_equity < 1.0:
            score += 1

    # 6. Increasing current ratio
    if prev_row is not None:
        prev_cr = _get(prev_row, "current_ratio")
        if not np.isnan(current_ratio) and not np.isnan(prev_cr):
            if current_ratio > prev_cr:
                score += 1
    else:
        if not np.isnan(current_ratio) and current_ratio > 1.5:
            score += 1

    # 7. No equity dilution (proxy: we don't have share count changes,
    #    so skip or give point if company is buying back)
    # Without share count data, give benefit of doubt
    score += 1

    # --- Operating Efficiency (2 signals) ---
    # 8. Improving gross margin
    if prev_row is not None:
        prev_gm = _get(prev_row, "gross_margin")
        if not np.isnan(gross_margin) and not np.isnan(prev_gm):
            if gross_margin > prev_gm:
                score += 1
    else:
        if not np.isnan(gross_margin) and gross_margin > 0.3:
            score += 1

    # 9. Improving asset turnover (proxy: revenue growth)
    if not np.isnan(revenue_growth_yoy) and revenue_growth_yoy > 0:
        score += 1

    return float(score)


def compute_interest_coverage(row: pd.Series) -> float:
    """Compute interest coverage ratio: EBIT / interest expense.

    Uses operating_margin × revenue_per_share as EBIT proxy,
    and debt_to_equity as interest expense proxy.
    """
    operating_margin = _get(row, "operating_margin")
    revenue_per_share = _get(row, "revenue_per_share")
    debt_to_equity = _get(row, "debt_to_equity")

    if np.isnan(operating_margin) or np.isnan(revenue_per_share):
        return float("nan")

    if np.isnan(debt_to_equity) or debt_to_equity <= 0:
        return 100.0  # No debt → effectively infinite coverage

    # Rough interest expense proxy
    ebit = operating_margin * revenue_per_share
    # Assume ~5% average interest rate on debt
    interest = debt_to_equity * 0.05
    return float(ebit / interest) if interest > 0 else 100.0


def _get(row: pd.Series, col: str) -> float:
    """Safely get a numeric value from a row."""
    try:
        val = row.get(col)
        if val is None:
            return float("nan")
        return float(val)
    except (TypeError, ValueError):
        return float("nan")


def process_ticker(ticker: str) -> int:
    """Compute financial scores for one ticker.

    Returns number of rows written (0 if insufficient data).
    """
    fund_path = FUNDAMENTALS_DIR / f"{ticker}.parquet"
    if not fund_path.exists():
        return 0

    try:
        fund_df = pd.read_parquet(fund_path)
    except Exception:
        logger.debug("Failed to read %s", fund_path, exc_info=True)
        return 0

    if fund_df.empty or "date" not in fund_df.columns:
        return 0

    fund_df["date"] = pd.to_datetime(fund_df["date"], utc=True)
    fund_df = fund_df.sort_values("date").reset_index(drop=True)

    rows: list[dict] = []
    for i in range(len(fund_df)):
        row = fund_df.iloc[i]
        prev_row = fund_df.iloc[i - 1] if i > 0 else None

        altman_z = compute_altman_z(row, prev_row)
        piotroski_f = compute_piotroski_f(row, prev_row)
        interest_cov = compute_interest_coverage(row)

        if np.isnan(altman_z) and np.isnan(piotroski_f):
            continue

        rows.append(
            {
                "date": row["date"],
                "altman_z": altman_z,
                "piotroski_f": piotroski_f,
                "interest_coverage": interest_cov,
            }
        )

    if not rows:
        return 0

    scores_df = pd.DataFrame(rows)
    output_path = OUTPUT_DIR / f"{ticker}.parquet"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    scores_df.to_parquet(output_path, index=False)
    return len(scores_df)


def main() -> None:
    if not FUNDAMENTALS_DIR.exists():
        logger.error("Fundamentals directory not found: %s", FUNDAMENTALS_DIR)
        sys.exit(1)

    tickers = sorted(p.stem for p in FUNDAMENTALS_DIR.glob("*.parquet"))
    logger.info("Processing %d tickers for financial scores...", len(tickers))

    total_rows = 0
    success = 0
    for i, ticker in enumerate(tickers):
        n = process_ticker(ticker)
        if n > 0:
            total_rows += n
            success += 1

        if (i + 1) % 50 == 0:
            logger.info(
                "[%d/%d] %d tickers with scores, %d total rows",
                i + 1,
                len(tickers),
                success,
                total_rows,
            )

    logger.info(
        "Done: %d/%d tickers with scores, %d total rows saved to %s",
        success,
        len(tickers),
        total_rows,
        OUTPUT_DIR,
    )


if __name__ == "__main__":
    main()
