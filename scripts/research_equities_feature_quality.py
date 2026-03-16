"""Audit equities feature quality for coverage and staleness.

Fast bounded audit to support pruning decisions without full training-runtime cost.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.equities.data.congressional_fetcher import CongressionalFetcher
from sibyl.domains.equities.data.earnings_fetcher import EarningsFetcher
from sibyl.domains.equities.data.grades_fetcher import GradesFetcher
from sibyl.domains.equities.data.growth_fetcher import GrowthFetcher
from sibyl.domains.equities.data.institutional_fetcher import InstitutionalFetcher
from sibyl.domains.equities.data.news_fetcher import EquityNewsFetcher
from sibyl.domains.equities.data.options_flow_fetcher import OptionsFlowFetcher
from sibyl.domains.equities.data.short_interest_fetcher import ShortInterestFetcher
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse
from sibyl.domains.equities.extractor import NAN, EquitiesFeatureExtractor
from sibyl.domains.shared.macro_provider import MacroDataProvider


@dataclass(frozen=True)
class QualityThresholds:
    min_coverage: float = 0.30
    max_staleness: float = 0.98


def _staleness_ratio(series: pd.Series) -> float:
    s = series.dropna()
    if len(s) <= 1:
        return np.nan
    unchanged = (s == s.shift(1)).iloc[1:]
    return float(unchanged.mean())


def _feature_quality_table(feature_df: pd.DataFrame) -> pd.DataFrame:
    rows: list[dict[str, float | int | str]] = []
    n_total = len(feature_df)
    by_ticker = feature_df.groupby(level="ticker", sort=False)

    for feat in feature_df.columns:
        col = feature_df[feat]
        non_null = int(col.notna().sum())
        coverage = float(non_null / n_total) if n_total else 0.0
        non_null_std = float(col.std(skipna=True)) if non_null > 1 else np.nan

        stale_vals: list[float] = []
        for _, grp in by_ticker:
            stale = _staleness_ratio(grp[feat])
            if not np.isnan(stale):
                stale_vals.append(stale)
        staleness = float(np.mean(stale_vals)) if stale_vals else np.nan

        rows.append(
            {
                "feature": feat,
                "non_null_count": non_null,
                "coverage": coverage,
                "staleness": staleness,
                "std_non_null": non_null_std,
            }
        )

    out = pd.DataFrame(rows)
    return out.sort_values(["coverage", "staleness"], ascending=[False, True]).reset_index(
        drop=True
    )


def _recommendations(
    quality_df: pd.DataFrame, thresholds: QualityThresholds
) -> tuple[pd.DataFrame, pd.DataFrame]:
    drop = quality_df[
        (quality_df["coverage"] < thresholds.min_coverage)
        | (quality_df["staleness"] > thresholds.max_staleness)
    ].copy()
    keep = quality_df.drop(drop.index).copy()
    return keep.reset_index(drop=True), drop.reset_index(drop=True)


def _latest_before(df: pd.DataFrame, dt: pd.Timestamp) -> dict[str, Any] | None:
    if df.empty:
        return None
    pit = df[df["date"] <= dt]
    if pit.empty:
        return None
    return pit.sort_values("date").iloc[-1].to_dict()


def _summarize_rows(
    store: EquityDataStore,
    tickers: list[str],
    max_dates_per_ticker: int,
) -> pd.DataFrame:
    extractor = EquitiesFeatureExtractor()

    try:
        macro = MacroDataProvider(data_dir="data/crypto").load() or None
    except Exception:
        macro = None

    rows: list[dict[str, Any]] = []

    def _safe_load(fn: Any, ticker: str) -> pd.DataFrame:
        try:
            return fn(ticker)
        except Exception:
            return pd.DataFrame()

    for ticker in tickers:
        prices = store.load_prices(ticker)
        if prices.empty or len(prices) < 120:
            continue

        prices = prices.sort_values("date").reset_index(drop=True)
        candidate_dates = prices["date"].iloc[::5].tail(max_dates_per_ticker).tolist()

        fundamentals = _safe_load(store.load_fundamentals, ticker)
        earnings = _safe_load(store.load_earnings, ticker)
        insider = _safe_load(store.load_insider_txns, ticker)
        analyses = _safe_load(store.load_analyses, ticker)
        news_df = _safe_load(store.load_news, ticker)
        institutional_df = _safe_load(store.load_institutional, ticker)
        short_df = _safe_load(store.load_short_interest, ticker)
        estimates_df = _safe_load(store.load_estimates, ticker)
        options_df = _safe_load(store.load_options_flow, ticker)
        congressional_df = _safe_load(store.load_congressional, ticker)
        price_targets_df = _safe_load(store.load_price_targets, ticker)
        financial_scores_df = _safe_load(store.load_financial_scores, ticker)
        grades_df = _safe_load(store.load_grades, ticker)
        growth_df = _safe_load(store.load_growth, ticker)

        peers_df = _safe_load(store.load_peers, ticker)
        peer_signals = None
        if not peers_df.empty:
            peer_signals = {
                "avg_momentum_1m": NAN,
                "avg_momentum_3m": NAN,
                "relative_valuation": NAN,
            }

        for dt in candidate_dates:
            prices_pit = prices[prices["date"] <= dt]
            fund_pit = (
                fundamentals[fundamentals["date"] <= dt] if not fundamentals.empty else fundamentals
            )
            earn_pit = earnings[earnings["date"] <= dt] if not earnings.empty else earnings

            insider_signals = None
            if not insider.empty:
                insider_pit = insider[
                    (insider["date"] <= dt) & (insider["date"] >= dt - pd.Timedelta(days=90))
                ]
                if not insider_pit.empty:
                    buys = insider_pit[insider_pit.get("transaction_type") == "P"]
                    sells = insider_pit[insider_pit.get("transaction_type") == "S"]
                    insider_signals = {
                        "buy_count": float(len(buys)),
                        "sell_count": float(len(sells)),
                    }

            llm_analysis = None
            if not analyses.empty:
                recent = analyses[analyses["date"] <= dt]
                if not recent.empty:
                    latest = recent.iloc[-1]
                    llm_analysis = {
                        "signal": latest.get("signal"),
                        "confidence": latest.get("confidence"),
                    }

            news_signals = None
            if not news_df.empty:
                pit = news_df[news_df["date"] <= dt]
                if not pit.empty:
                    news_signals = EquityNewsFetcher.compute_news_signals(pit.to_dict("records"))

            inst_signals = None
            if not institutional_df.empty:
                pit = institutional_df[institutional_df["date"] <= dt]
                if not pit.empty:
                    inst_signals = InstitutionalFetcher.compute_institutional_signals(
                        pit.to_dict("records")
                    )

            short_signals = None
            if not short_df.empty:
                pit = short_df[short_df["date"] <= dt]
                if not pit.empty:
                    short_signals = ShortInterestFetcher.compute_short_signals(
                        pit.to_dict("records")
                    )

            estimates_data = _latest_before(estimates_df, dt) if not estimates_df.empty else None

            options_flow = None
            if not options_df.empty:
                pit = options_df[options_df["date"] <= dt]
                if not pit.empty:
                    options_flow = OptionsFlowFetcher.compute_options_signals(
                        pit.sort_values("date").iloc[-1].to_dict()
                    )

            cong_signals = None
            if not congressional_df.empty:
                pit = congressional_df[congressional_df["date"] <= dt]
                if not pit.empty:
                    cong_signals = CongressionalFetcher.compute_congressional_signals(
                        pit.to_dict("records")
                    )

            pt_data = _latest_before(price_targets_df, dt) if not price_targets_df.empty else None

            fs_data = None
            if not financial_scores_df.empty:
                pit = financial_scores_df[financial_scores_df["date"] <= dt]
                if not pit.empty:
                    latest = pit.sort_values("date").iloc[-1]
                    fs_data = {
                        "altman_z": latest.get("altman_z"),
                        "piotroski_f": latest.get("piotroski_f"),
                        "interest_coverage": latest.get("interest_coverage"),
                    }

            grades_signals = None
            if not grades_df.empty:
                pit = grades_df[grades_df["date"] <= dt]
                if not pit.empty:
                    grades_signals = GradesFetcher.compute_grade_signals(pit.to_dict("records"))

            growth_signals = None
            if not growth_df.empty:
                pit = growth_df[growth_df["date"] <= dt]
                if not pit.empty:
                    growth_signals = GrowthFetcher.compute_growth_signals(pit.to_dict("records"))

            fund_dict = (
                fund_pit.sort_values("date").iloc[-1].to_dict() if not fund_pit.empty else None
            )
            if fund_dict is not None and not earn_pit.empty:
                earn_signals = EarningsFetcher.compute_earnings_signals(earn_pit.to_dict("records"))
                fund_dict["earnings_surprise_avg"] = earn_signals["avg_surprise_pct"]
                fund_dict["earnings_surprise_streak"] = earn_signals["surprise_streak"]
                fund_dict["revenue_beat_rate"] = earn_signals["revenue_beat_rate"]

            feats = extractor.extract(
                prices=prices_pit,
                fundamentals=fund_dict,
                llm_analysis=llm_analysis,
                insider_signals=insider_signals,
                macro=macro,
                as_of=dt,
                news_signals=news_signals,
                institutional_signals=inst_signals,
                short_interest_signals=short_signals,
                estimates_data=estimates_data,
                options_flow=options_flow,
                congressional_signals=cong_signals,
                price_target_data=pt_data,
                financial_scores=fs_data,
                grades_signals=grades_signals,
                growth_signals=growth_signals,
                peer_signals=peer_signals,
            )
            feats["_ticker"] = ticker
            feats["_date"] = dt
            rows.append(feats)

    if not rows:
        raise RuntimeError("No feature rows extracted for audit.")

    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["_date"], utc=True)
    df["ticker"] = df["_ticker"]
    df = df.set_index(["ticker", "date"]).sort_index()
    return df.drop(columns=["_ticker", "_date"])


def _write_markdown_report(
    report_path: Path,
    *,
    generated_at: datetime,
    n_samples: int,
    n_features: int,
    n_tickers: int,
    n_keep: int,
    n_drop: int,
    thresholds: QualityThresholds,
    top_keep: pd.DataFrame,
    top_drop: pd.DataFrame,
) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)

    def _tbl(df: pd.DataFrame, limit: int = 20) -> str:
        if df.empty:
            return "_None_"
        slim = df.head(limit).copy()
        for col in ("coverage", "staleness", "std_non_null"):
            if col in slim:
                slim[col] = slim[col].map(lambda x: f"{x:.4f}" if pd.notna(x) else "nan")
        return f"```\n{slim.to_string(index=False)}\n```"

    text = f"""# Equities Feature Quality Audit
**Generated**: {generated_at.isoformat()}

## Scope
- Tickers audited: `{n_tickers}`
- Samples: `{n_samples}`
- Features audited: `{n_features}`
- Coverage threshold: `< {thresholds.min_coverage:.2f}` => drop
- Staleness threshold: `> {thresholds.max_staleness:.2f}` => drop

## Summary
- Keep: `{n_keep}`
- Drop: `{n_drop}`
- Target retained range from plan: `25-40` robust features

## Top Keep Candidates (by coverage/stability)
{_tbl(top_keep, 25)}

## Top Drop Candidates (sparse or stale)
{_tbl(top_drop, 50)}
"""
    report_path.write_text(text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Equities feature quality audit")
    parser.add_argument("--max-tickers", type=int, default=40)
    parser.add_argument("--max-dates-per-ticker", type=int, default=24)
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    out_dir = root / "reports" / "equities_feature_quality"
    out_dir.mkdir(parents=True, exist_ok=True)

    thresholds = QualityThresholds()
    store = EquityDataStore("data/equities")
    universe = EquityUniverse()
    tickers = universe.get_tickers()[: args.max_tickers]

    print(
        f"Building bounded audit matrix:"
        f" {len(tickers)} tickers,"
        f" up to {args.max_dates_per_ticker} dates/ticker"
    )
    feature_df = _summarize_rows(store, tickers, args.max_dates_per_ticker)

    quality_df = _feature_quality_table(feature_df)
    keep_df, drop_df = _recommendations(quality_df, thresholds)

    quality_csv = out_dir / "quality_metrics.csv"
    keep_csv = out_dir / "recommended_keep.csv"
    drop_csv = out_dir / "recommended_drop.csv"

    quality_df.to_csv(quality_csv, index=False)
    keep_df.to_csv(keep_csv, index=False)
    drop_df.to_csv(drop_csv, index=False)

    metadata = {
        "generated_at": datetime.now(UTC).isoformat(),
        "samples": int(len(feature_df)),
        "features": int(len(feature_df.columns)),
        "tickers": int(len(tickers)),
        "max_dates_per_ticker": int(args.max_dates_per_ticker),
        "thresholds": {
            "min_coverage": thresholds.min_coverage,
            "max_staleness": thresholds.max_staleness,
        },
        "keep_count": int(len(keep_df)),
        "drop_count": int(len(drop_df)),
    }
    (out_dir / "metadata.json").write_text(json.dumps(metadata, indent=2))

    report_md = out_dir / "README.md"
    _write_markdown_report(
        report_md,
        generated_at=datetime.now(UTC),
        n_samples=len(feature_df),
        n_features=len(feature_df.columns),
        n_tickers=len(tickers),
        n_keep=len(keep_df),
        n_drop=len(drop_df),
        thresholds=thresholds,
        top_keep=keep_df,
        top_drop=drop_df,
    )

    print(f"Saved: {quality_csv}")
    print(f"Saved: {keep_csv}")
    print(f"Saved: {drop_csv}")
    print(f"Saved: {report_md}")


if __name__ == "__main__":
    main()
