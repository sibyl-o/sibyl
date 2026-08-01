"""Parquet-based storage for equity data.

Stores price, fundamental, analysis, insider transaction, earnings,
news, institutional holdings, short interest, estimates, filing metadata,
transcripts, options flow, and congressional trading data as parquet
files in a configurable directory.  Follows the CryptoDataStore pattern:
merge-save with dedup by timestamp.

Usage:
    store = EquityDataStore("data/equities")
    store.save_prices("AAPL", df)
    df = store.load_prices("AAPL")
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Acquire an exclusive file lock on *path*.lock for the duration of the block."""
    lock_path = path.with_name(path.name + ".lock")
    lock_fd = open(lock_path, "w")  # noqa: SIM115
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


_PRICE_COLS = ["date", "open", "high", "low", "close", "volume", "vwap"]
_FUNDAMENTAL_COLS = [
    "date",
    # PIT availability: first NYSE session the filing's numbers were public
    # (from the SEC acceptedDate). The PIT walker filters on this instead of
    # the fiscal period-end `date` when SIBYL_PIT_FUNDAMENTALS is enabled.
    "available_date",
    "pe",
    "pb",
    "ps",
    "ev_ebitda",
    "roe",
    "roa",
    "debt_to_equity",
    "current_ratio",
    "gross_margin",
    "operating_margin",
    "net_margin",
    "dividend_yield",
    "payout_ratio",
    # Phase 2 additions:
    "forward_pe",
    "roic",
    "revenue_growth_yoy",
    "earnings_growth_yoy",
    "fcf_yield",
    "revenue_per_share",
    "book_value_per_share",
    "margin_expansion",
    # FMP Premium additions:
    "tangible_book_per_share",
    "working_capital_per_share",
    "ev_to_revenue",
]
_PRICE_TARGET_COLS = [
    "date",
    "avg_target",
    "high_target",
    "low_target",
    "analyst_count",
]
_ANALYSIS_COLS = ["date", "ticker", "analysis_type", "signal", "confidence", "text"]
_INSIDER_COLS = [
    "date",
    "insider_name",
    "title",
    "transaction_type",
    "shares",
    "price",
    "value",
    "shares_owned_after",
]
_EARNINGS_COLS = [
    "date",
    "eps_estimated",
    "eps_actual",
    "surprise_pct",
    "revenue_estimated",
    "revenue_actual",
]
_NEWS_COLS = ["date", "title", "source", "description", "sentiment", "keywords"]
_INSTITUTIONAL_COLS = [
    "date",
    "institution_count",
    "shares_held_total",
    "shares_change_pct",
    "top10_concentration",
]
_SHORT_INTEREST_COLS = [
    "date",
    "short_interest",
    "short_pct_float",
    "days_to_cover",
    "short_change_pct",
]
_ESTIMATES_COLS = [
    "date",
    "estimated_eps_avg",
    "estimated_revenue_avg",
    "number_of_analysts",
    "eps_revision_pct",
]
_FILING_META_COLS = [
    "date",
    "form_type",
    "accession_number",
    "primary_document_url",
]
_TRANSCRIPT_COLS = ["date", "quarter", "year", "text"]
_OPTIONS_FLOW_COLS = [
    "date",
    "put_call_ratio",
    "iv_percentile",
    "unusual_volume_flag",
    "options_volume_ratio",
]
_CONGRESSIONAL_COLS = [
    "date",
    "representative",
    "chamber",
    "transaction_type",
    "amount_range",
]
_GRADES_COLS = [
    "date",
    "grading_company",
    "previous_grade",
    "new_grade",
]
_GROWTH_COLS = [
    "date",
    "revenue_growth",
    "eps_growth",
    "net_income_growth",
    "gross_profit_growth",
    "operating_income_growth",
    "fcf_growth",
    "rd_expense_growth",
    "sga_growth",
]
_FINANCIAL_SCORE_COLS = [
    "date",
    "altman_z",
    "piotroski_f",
    "interest_coverage",
]
_CASH_FLOW_COLS = [
    "date",
    "operating_cash_flow",
    "capital_expenditure",
    "free_cash_flow",
    "net_income",
    "depreciation",
    "stock_compensation",
    "change_working_capital",
    "dividends_paid",
    "share_repurchase",
    "debt_repayment",
]
_FMP_VALUE_COLS = [
    "date",
    "fmp_dcf_value",
    "fmp_dcf_upside",
    "fmp_dcf_margin_of_safety",
    "fmp_ev_current",
    "fmp_ev_change_1y",
    "fmp_ev_to_mcap",
    "fmp_div_yield",
    "fmp_div_growth_3y",
    "fmp_div_payout_consistency",
    "fmp_div_years",
    "fmp_gross_margin_ttm",
    "fmp_net_margin_ttm",
    "fmp_roe_ttm",
    "fmp_roa_ttm",
    "fmp_fcf_yield_ttm",
    "fmp_ev_to_ebitda_ttm",
    "fmp_net_debt_to_ebitda_ttm",
    "fmp_owner_earnings",
    "fmp_maintenance_capex_ratio",
    "fmp_overall_score",
    "fmp_dcf_score",
    "fmp_roe_score",
    "fmp_roa_score",
    "fmp_de_score",
    "fmp_pe_score",
]
_UW_INSIDER_COLS = [
    "date",
    "uw_insider_net_buys",
    "uw_insider_buy_value",
    "uw_insider_sell_value",
    "uw_insider_buy_ratio",
    "uw_insider_officer_buys",
    "uw_insider_cluster_flag",
    "uw_insider_conviction",
]
_UW_GREEKS_COLS = [
    "date",
    "uw_net_gex",
    "uw_net_delta",
    "uw_gex_zscore",
    "uw_vanna_exposure",
    "uw_charm_exposure",
    "uw_gex_sign",
    "uw_delta_skew",
]
_UW_VOLATILITY_COLS = [
    "date",
    "uw_iv_current",
    "uw_rv_current",
    "uw_iv_rv_spread",
    "uw_iv_rank",
    "uw_iv_percentile",
    "uw_iv_term_slope",
    "uw_implied_move_30d",
    "uw_vol_regime",
]
_UW_SHORTS_COLS = [
    "date",
    "uw_si_float_pct",
    "uw_days_to_cover",
    "uw_si_change",
    "uw_short_vol_ratio",
    "uw_short_vol_zscore",
    "uw_ftd_level",
    "uw_borrow_rate",
    "uw_squeeze_score",
]
# ── Tier-1-3 fan-out columns (added 2026-05-09 per ADR-004) ──
_UW_ETF_HOLDINGS_COLS = [
    "date",
    "holding_ticker",
    "name",
    "sector",
    "weight",
    "shares",
    "close",
    "prev_price",
    "volume",
    "avg30_volume",
    "call_premium",
    "put_premium",
    "bullish_premium",
    "bearish_premium",
]
_UW_INSIDER_FLOW_COLS = [
    "date",
    "buy_sell",
    "premium",
    "transactions",
    "uniq_insiders",
    "volume",
    "avg_price",
]
_FMP_DIVIDENDS_COLS = [
    "date",
    "symbol",
    "dividend",
    "adj_dividend",
    "record_date",
    "payment_date",
    "declaration_date",
    "frequency",
    "yield",
]
_FMP_SPLITS_COLS = [
    "date",
    "symbol",
    "numerator",
    "denominator",
    "ratio",
]
_FMP_IPOS_COLS = [
    "date",
    "symbol",
    "company",
    "exchange",
    "price_range",
    "shares",
    "market_cap",
]
_SEC_8K_COLS = [
    "filing_date",
    "accession_number",
    "raw_items",
    "item_codes",
    "categories",
    "is_high_impact",
]
_SEC_13D_COLS = [
    "filing_date",
    "accession_number",
    "form_type",
    "is_amendment",
]
# FMP ``/stable/delisted-companies`` payload shape (verified entitled on the
# production key 2026-08-01). This is the AFFIRMATIVE half of the dead-vs-stale
# discrimination: a frozen price file says only "no new bars", which a fetch
# outage produces just as readily as a delisting. A row here is the vendor
# stating the symbol stopped trading.
#
# NOT purchasable on this plan: ``/stable/historical-sp500-constituent`` returns
# 402, so a point-in-time constituent history cannot be built. Do not try — a
# half-built one is worse than none.
_DELISTING_COLS = [
    "symbol",
    "companyName",
    "exchange",
    "ipoDate",
    "delistedDate",
]
_FINNHUB_EARNINGS_COLS = [
    "date",
    "symbol",
    "hour",
    "eps_estimate",
    "eps_actual",
    "revenue_estimate",
    "revenue_actual",
    "year",
    "quarter",
]


class EquityDataStore:
    """Read/write equity data as parquet files."""

    def __init__(self, data_dir: str | Path = "data/equities") -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)

    @property
    def data_dir(self) -> Path:
        """Return the data directory path."""
        return self._dir

    # ── Generic parquet helpers ────────────────────────────

    def _save_df(
        self,
        path: Path,
        new_df: pd.DataFrame,
        dedup_col: str | list[str] = "date",
        *,
        overwrite: bool = False,
    ) -> int:
        """Merge-save a DataFrame to parquet, deduplicating by dedup_col.

        Args:
            dedup_col: Column name or list of column names for dedup.
                Use a list for event-level data with multiple records
                per date (e.g. dark pool prints, options flow).
            overwrite: when True, REPLACE the file with ``new_df`` (deduped +
                sorted) instead of merging with the existing rows. The default
                merge path keeps out-of-window rows and only overwrites
                overlapping dates via ``keep="last"``, so a *partial* re-fetch
                can never repair a corrupt/mis-scaled prefix that falls outside
                the fetch window — a stale prefix silently survives. A
                full-history repair re-ingest passes ``overwrite=True`` so no
                stale prefix can survive. See
                ``docs/runbooks/price_cache_seam_repair.md``.
        """
        if new_df.empty:
            return 0

        sort_col = dedup_col if isinstance(dedup_col, str) else dedup_col[0]
        dedup_subset = [dedup_col] if isinstance(dedup_col, str) else dedup_col

        # Convert sort column to datetime if it looks like a date column.
        # Non-date columns (e.g., "peer" for peers data) are left as-is.
        _is_date_col = sort_col in new_df.columns and (
            pd.api.types.is_datetime64_any_dtype(new_df[sort_col])
            or sort_col in ("date", "timestamp", "trade_date")
        )
        if _is_date_col:
            new_df[sort_col] = pd.to_datetime(new_df[sort_col], utc=True)

        path.parent.mkdir(parents=True, exist_ok=True)
        with _file_lock(path):
            if path.exists() and not overwrite:
                existing = pd.read_parquet(path)
                if _is_date_col and sort_col in existing.columns:
                    existing[sort_col] = pd.to_datetime(existing[sort_col], utc=True)
                combined = pd.concat([existing, new_df], ignore_index=True)
                combined = combined.drop_duplicates(subset=dedup_subset, keep="last")
                if sort_col in combined.columns:
                    combined = combined.sort_values(sort_col).reset_index(drop=True)
            elif overwrite:
                # Full replace: any existing file is discarded so a stale /
                # mis-scaled prefix cannot survive. Still dedup the incoming
                # frame (a paginated fetch can repeat a boundary bar) and sort.
                combined = new_df.drop_duplicates(subset=dedup_subset, keep="last")
                if sort_col in combined.columns:
                    combined = combined.sort_values(sort_col).reset_index(drop=True)
            else:
                combined = new_df.sort_values(sort_col).reset_index(drop=True)

            # Atomic write: temp file then rename
            tmp_path = path.with_suffix(".parquet.tmp")
            combined.to_parquet(tmp_path, index=False)
            os.replace(str(tmp_path), str(path))
        logger.info("Saved %d rows to %s", len(combined), path)
        return len(combined)

    def _load_df(
        self,
        path: Path,
        columns: list[str],
        start: datetime | None = None,
        end: datetime | None = None,
        date_col: str = "date",
        convert_date: bool = True,
    ) -> pd.DataFrame:
        """Load a parquet file with optional time filtering."""
        if not path.exists():
            return pd.DataFrame(columns=columns)

        df = pd.read_parquet(path)
        if convert_date:
            df[date_col] = pd.to_datetime(df[date_col], utc=True)

            if start is not None:
                start_ts = pd.Timestamp(start)
                if start_ts.tzinfo is None and df[date_col].dt.tz is not None:
                    start_ts = start_ts.tz_localize("UTC")
                df = df[df[date_col] >= start_ts]
            if end is not None:
                end_ts = pd.Timestamp(end)
                if end_ts.tzinfo is None and df[date_col].dt.tz is not None:
                    end_ts = end_ts.tz_localize("UTC")
                df = df[df[date_col] <= end_ts]

        return df.reset_index(drop=True)

    # ── Prices ─────────────────────────────────────────────

    def _price_path(self, ticker: str) -> Path:
        return self._dir / "prices" / f"{ticker.upper()}.parquet"

    def save_prices(self, ticker: str, df: pd.DataFrame, *, overwrite: bool = False) -> int:
        """Save daily OHLCV prices, returns total rows.

        ``overwrite=True`` does a full REPLACE rather than a merge — used by the
        targeted full-history repair re-ingest
        (``scripts/reingest_ticker_prices.py``) so a corrupt/mis-scaled prefix
        cannot survive. See ``docs/runbooks/price_cache_seam_repair.md``.
        """
        return self._save_df(self._price_path(ticker), df, overwrite=overwrite)

    def backup_prices(self, ticker: str) -> Path | None:
        """Copy the existing price parquet to a timestamped ``.bak`` sidecar.

        Returns the backup path, or ``None`` if there was nothing to back up.
        Called by the repair re-ingest (``scripts/reingest_ticker_prices.py``)
        immediately before an ``overwrite=True`` write, so the pre-repair series
        is always recoverable even if the fresh fetch turns out worse. Runs under
        the same file lock as writes. See ``docs/runbooks/price_cache_seam_repair.md``.
        """
        src = self._price_path(ticker)
        # Check before locking: _file_lock opens `<path>.lock`, which fails if the
        # prices/ dir doesn't exist yet (nothing to back up in that case anyway).
        if not src.exists():
            return None
        with _file_lock(src):
            if not src.exists():  # re-check under lock (TOCTOU)
                return None
            ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
            dst = src.with_name(f"{src.name}.bak.{ts}")
            shutil.copy2(src, dst)
            return dst

    def load_prices(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load daily prices. Columns: date, open, high, low, close, volume, vwap."""
        return self._load_df(self._price_path(ticker), _PRICE_COLS, start, end)

    # ── Fundamentals ───────────────────────────────────────

    def _fundamental_path(self, ticker: str) -> Path:
        return self._dir / "fundamentals" / f"{ticker.upper()}.parquet"

    def save_fundamentals(self, ticker: str, df: pd.DataFrame) -> int:
        """Save fundamental ratios, returns total rows."""
        return self._save_df(self._fundamental_path(ticker), df)

    def load_fundamentals(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load fundamental data. Columns: date, pe, pb, ps, ev_ebitda, roe, roa, ..."""
        return self._load_df(
            self._fundamental_path(ticker),
            _FUNDAMENTAL_COLS,
            start,
            end,
        )

    # ── Analyses (LLM / Claude) ────────────────────────────

    def _analysis_path(self, ticker: str) -> Path:
        return self._dir / "analyses" / f"{ticker.upper()}.parquet"

    def save_analyses(self, ticker: str, df: pd.DataFrame) -> int:
        """Save analysis results (e.g. LLM-generated), returns total rows."""
        return self._save_df(self._analysis_path(ticker), df)

    def load_analyses(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load analyses. Columns: date, ticker, analysis_type, signal, confidence, text."""
        return self._load_df(
            self._analysis_path(ticker),
            _ANALYSIS_COLS,
            start,
            end,
        )

    # ── Insider transactions ───────────────────────────────

    def _insider_path(self, ticker: str) -> Path:
        return self._dir / "insider" / f"{ticker.upper()}.parquet"

    def save_insider_txns(self, ticker: str, df: pd.DataFrame) -> int:
        """Save insider transaction data, returns total rows."""
        return self._save_df(self._insider_path(ticker), df)

    def load_insider_txns(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load insider transactions. Columns: date, insider_name, title, ..."""
        return self._load_df(
            self._insider_path(ticker),
            _INSIDER_COLS,
            start,
            end,
        )

    # ── Earnings ───────────────────────────────────────────

    def _earnings_path(self, ticker: str) -> Path:
        return self._dir / "earnings" / f"{ticker.upper()}.parquet"

    def save_earnings(self, ticker: str, df: pd.DataFrame) -> int:
        """Save earnings history, returns total rows."""
        return self._save_df(self._earnings_path(ticker), df)

    def load_earnings(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load earnings. Columns: date, eps_estimated, eps_actual, surprise_pct, ..."""
        return self._load_df(
            self._earnings_path(ticker),
            _EARNINGS_COLS,
            start,
            end,
        )

    # ── News ──────────────────────────────────────────────

    def _news_path(self, ticker: str) -> Path:
        return self._dir / "news" / f"{ticker.upper()}.parquet"

    def save_news(self, ticker: str, df: pd.DataFrame) -> int:
        """Save news articles, returns total rows."""
        return self._save_df(self._news_path(ticker), df)

    def load_news(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load news. Columns: date, title, source, description, sentiment, keywords."""
        return self._load_df(self._news_path(ticker), _NEWS_COLS, start, end)

    # ── Institutional Holdings ────────────────────────────

    def _institutional_path(self, ticker: str) -> Path:
        return self._dir / "institutional" / f"{ticker.upper()}.parquet"

    def save_institutional(self, ticker: str, df: pd.DataFrame) -> int:
        """Save institutional holdings, returns total rows."""
        return self._save_df(self._institutional_path(ticker), df)

    def load_institutional(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load institutional. Columns: date, institution_count, shares_held_total, ..."""
        return self._load_df(
            self._institutional_path(ticker),
            _INSTITUTIONAL_COLS,
            start,
            end,
        )

    # ── Short Interest ────────────────────────────────────

    def _short_interest_path(self, ticker: str) -> Path:
        return self._dir / "short_interest" / f"{ticker.upper()}.parquet"

    def save_short_interest(self, ticker: str, df: pd.DataFrame) -> int:
        """Save short interest data, returns total rows."""
        return self._save_df(self._short_interest_path(ticker), df)

    def load_short_interest(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load short interest. Columns: date, short_interest, short_pct_float, ..."""
        return self._load_df(
            self._short_interest_path(ticker),
            _SHORT_INTEREST_COLS,
            start,
            end,
        )

    # ── Estimates ─────────────────────────────────────────

    def _estimates_path(self, ticker: str) -> Path:
        return self._dir / "estimates" / f"{ticker.upper()}.parquet"

    def save_estimates(self, ticker: str, df: pd.DataFrame) -> int:
        """Save analyst estimates, returns total rows."""
        return self._save_df(self._estimates_path(ticker), df)

    def load_estimates(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load estimates. Columns: date, estimated_eps_avg, ..."""
        return self._load_df(
            self._estimates_path(ticker),
            _ESTIMATES_COLS,
            start,
            end,
        )

    # ── Filing Metadata ───────────────────────────────────

    def _filing_meta_path(self, ticker: str) -> Path:
        return self._dir / "filings" / f"{ticker.upper()}.parquet"

    def save_filing_meta(self, ticker: str, df: pd.DataFrame) -> int:
        """Save filing metadata (10-K/10-Q/8-K), returns total rows."""
        return self._save_df(self._filing_meta_path(ticker), df)

    def load_filing_meta(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load filing metadata. Columns: date, form_type, accession_number, ..."""
        return self._load_df(
            self._filing_meta_path(ticker),
            _FILING_META_COLS,
            start,
            end,
        )

    # ── Transcripts ───────────────────────────────────────

    def _transcript_path(self, ticker: str) -> Path:
        return self._dir / "transcripts" / f"{ticker.upper()}.parquet"

    def save_transcripts(self, ticker: str, df: pd.DataFrame) -> int:
        """Save earnings call transcripts, returns total rows."""
        return self._save_df(self._transcript_path(ticker), df)

    def load_transcripts(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load transcripts. Columns: date, quarter, year, text."""
        return self._load_df(
            self._transcript_path(ticker),
            _TRANSCRIPT_COLS,
            start,
            end,
        )

    # ── Options Flow ──────────────────────────────────────

    def _options_flow_path(self, ticker: str) -> Path:
        return self._dir / "options_flow" / f"{ticker.upper()}.parquet"

    def save_options_flow(self, ticker: str, df: pd.DataFrame) -> int:
        """Save options flow snapshot, returns total rows."""
        return self._save_df(self._options_flow_path(ticker), df)

    def load_options_flow(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load options flow. Columns: date, put_call_ratio, iv_percentile, ..."""
        return self._load_df(
            self._options_flow_path(ticker),
            _OPTIONS_FLOW_COLS,
            start,
            end,
        )

    # ── Congressional Trading ─────────────────────────────

    def _congressional_path(self, ticker: str) -> Path:
        return self._dir / "congressional" / f"{ticker.upper()}.parquet"

    def save_congressional(self, ticker: str, df: pd.DataFrame) -> int:
        """Save congressional trading data, returns total rows."""
        return self._save_df(self._congressional_path(ticker), df)

    def load_congressional(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load congressional. Columns: date, representative, chamber, ..."""
        return self._load_df(
            self._congressional_path(ticker),
            _CONGRESSIONAL_COLS,
            start,
            end,
        )

    # ── Price Targets ─────────────────────────────────────

    def _price_target_path(self, ticker: str) -> Path:
        return self._dir / "price_targets" / f"{ticker.upper()}.parquet"

    def save_price_targets(self, ticker: str, df: pd.DataFrame) -> int:
        """Save analyst price target consensus, returns total rows."""
        return self._save_df(self._price_target_path(ticker), df)

    def load_price_targets(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load price targets. Columns: date, avg_target, high_target, low_target, analyst_count."""
        return self._load_df(
            self._price_target_path(ticker),
            _PRICE_TARGET_COLS,
            start,
            end,
        )

    # ── Financial Scores ────────────────────────────────────

    def _financial_score_path(self, ticker: str) -> Path:
        return self._dir / "financial_scores" / f"{ticker.upper()}.parquet"

    def save_financial_scores(self, ticker: str, df: pd.DataFrame) -> int:
        """Save financial scores (Altman Z, Piotroski F, interest coverage)."""
        return self._save_df(self._financial_score_path(ticker), df)

    def load_financial_scores(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load financial scores. Columns: date, altman_z, piotroski_f, interest_coverage."""
        return self._load_df(
            self._financial_score_path(ticker),
            _FINANCIAL_SCORE_COLS,
            start,
            end,
        )

    # ── Grades ─────────────────────────────────────────────

    def _grades_path(self, ticker: str) -> Path:
        return self._dir / "grades" / f"{ticker.upper()}.parquet"

    def save_grades(self, ticker: str, df: pd.DataFrame) -> int:
        """Save analyst grades (upgrade/downgrade), returns total rows."""
        return self._save_df(self._grades_path(ticker), df)

    def load_grades(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load grades. Columns: date, grading_company, previous_grade, new_grade."""
        return self._load_df(
            self._grades_path(ticker),
            _GRADES_COLS,
            start,
            end,
        )

    # ── Growth ─────────────────────────────────────────────

    def _growth_path(self, ticker: str) -> Path:
        return self._dir / "growth" / f"{ticker.upper()}.parquet"

    def save_growth(self, ticker: str, df: pd.DataFrame) -> int:
        """Save quarterly financial growth metrics, returns total rows."""
        return self._save_df(self._growth_path(ticker), df)

    def load_growth(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load growth. Columns: date, revenue_growth, eps_growth, ..."""
        return self._load_df(
            self._growth_path(ticker),
            _GROWTH_COLS,
            start,
            end,
        )

    # ── Cash Flow ─────────────────────────────────────────

    def _cash_flow_path(self, ticker: str) -> Path:
        return self._dir / "cash_flow" / f"{ticker.upper()}.parquet"

    def save_cash_flow(self, ticker: str, df: pd.DataFrame) -> int:
        """Save annual cash flow statements, returns total rows."""
        return self._save_df(self._cash_flow_path(ticker), df)

    def load_cash_flow(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load cash flow statements."""
        return self._load_df(
            self._cash_flow_path(ticker),
            _CASH_FLOW_COLS,
            start,
            end,
        )

    # ── Peers ─────────────────────────────────────────────

    def _peers_path(self, ticker: str) -> Path:
        return self._dir / "peers" / f"{ticker.upper()}.parquet"

    def save_peers(self, ticker: str, df: pd.DataFrame) -> int:
        """Save peer list, returns total rows."""
        # Use dedup_col="peer" since there's no date column for static peers
        return self._save_df(self._peers_path(ticker), df, dedup_col="peer")

    def load_peers(self, ticker: str) -> pd.DataFrame:
        """Load peer list. Columns: peer."""
        return self._load_df(
            self._peers_path(ticker),
            ["peer"],
            date_col="peer",
            convert_date=False,
        )

    # ── Dark Pool (Unusual Whales) ────────────────────────

    def _dark_pool_path(self, ticker: str) -> Path:
        return self._dir / "dark_pool" / f"{ticker.upper()}.parquet"

    def save_dark_pool(self, ticker: str, df: pd.DataFrame) -> int:
        """Save dark pool print data, returns total rows."""
        return self._save_df(
            self._dark_pool_path(ticker),
            df,
            dedup_col=["date", "price", "size"],
        )

    def load_dark_pool(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load dark pool prints.

        Columns: date, price, size, nbbo_bid, nbbo_ask, side.
        """
        return self._load_df(
            self._dark_pool_path(ticker),
            ["date", "price", "size", "nbbo_bid", "nbbo_ask", "side"],
            start,
            end,
        )

    # ── UW Options Flow ─────────────────────────────────────

    def _uw_flow_path(self, ticker: str) -> Path:
        return self._dir / "uw_flow" / f"{ticker.upper()}.parquet"

    def save_uw_flow(self, ticker: str, df: pd.DataFrame) -> int:
        """Save Unusual Whales options flow data, returns total rows."""
        return self._save_df(
            self._uw_flow_path(ticker),
            df,
            dedup_col=["date", "premium", "option_type", "strike"],
        )

    def load_uw_flow(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load UW options flow.

        Columns: date, premium, option_type, strike, expiry, sentiment,
        is_sweep, is_block, ask_side_premium, bid_side_premium,
        is_bullish, is_institutional.
        """
        return self._load_df(
            self._uw_flow_path(ticker),
            [
                "date",
                "premium",
                "option_type",
                "strike",
                "expiry",
                "sentiment",
                "is_sweep",
                "is_block",
                "ask_side_premium",
                "bid_side_premium",
                "is_bullish",
                "is_institutional",
            ],
            start,
            end,
        )

    # ── UW Congressional ─────────────────────────────────────

    def _uw_congressional_path(self, ticker: str) -> Path:
        return self._dir / "uw_congressional" / f"{ticker.upper()}.parquet"

    def save_uw_congressional(self, ticker: str, df: pd.DataFrame) -> int:
        """Save UW congressional trade data, returns total rows."""
        return self._save_df(
            self._uw_congressional_path(ticker),
            df,
            dedup_col=["date", "representative", "transaction_type"],
        )

    def load_uw_congressional(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load UW congressional trades.

        Columns: date, ticker, representative, chamber, transaction_type,
        amount_range, party, transaction_date, disclosure_date,
        filing_delay_days.
        """
        return self._load_df(
            self._uw_congressional_path(ticker),
            [
                "date",
                "ticker",
                "representative",
                "chamber",
                "transaction_type",
                "amount_range",
                "party",
                "transaction_date",
                "disclosure_date",
                "filing_delay_days",
            ],
            start,
            end,
        )

    # ── UW Market Tide (market-wide, not per-ticker) ──────────

    def _uw_market_tide_path(self) -> Path:
        return self._dir / "uw_market_tide" / "market_tide.parquet"

    def save_uw_market_tide(self, df: pd.DataFrame) -> int:
        """Save market-wide tide snapshot, returns total rows."""
        return self._save_df(self._uw_market_tide_path(), df)

    def load_uw_market_tide(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load market-wide tide data.

        Columns: date, market_tide, call_premium, put_premium,
        institutional_flow, retail_flow.
        """
        return self._load_df(
            self._uw_market_tide_path(),
            [
                "date",
                "market_tide",
                "call_premium",
                "put_premium",
                "institutional_flow",
                "retail_flow",
            ],
            start,
            end,
        )

    # ── FMP Value ─────────────────────────────────────────

    def _fmp_value_path(self, ticker: str) -> Path:
        return self._dir / "fmp_value" / f"{ticker.upper()}.parquet"

    def save_fmp_value(self, ticker: str, df: pd.DataFrame) -> int:
        return self._save_df(self._fmp_value_path(ticker), df)

    def load_fmp_value(self, ticker: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._fmp_value_path(ticker), _FMP_VALUE_COLS, start, end)

    # ── UW Insider ────────────────────────────────────────

    def _uw_insider_path(self, ticker: str) -> Path:
        return self._dir / "uw_insider" / f"{ticker.upper()}.parquet"

    def save_uw_insider(self, ticker: str, df: pd.DataFrame) -> int:
        return self._save_df(self._uw_insider_path(ticker), df)

    def load_uw_insider(self, ticker: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._uw_insider_path(ticker), _UW_INSIDER_COLS, start, end)

    # ── UW Greeks/GEX ────────────────────────────────────

    def _uw_greeks_path(self, ticker: str) -> Path:
        return self._dir / "uw_greeks" / f"{ticker.upper()}.parquet"

    def save_uw_greeks(self, ticker: str, df: pd.DataFrame) -> int:
        return self._save_df(self._uw_greeks_path(ticker), df)

    def load_uw_greeks(self, ticker: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._uw_greeks_path(ticker), _UW_GREEKS_COLS, start, end)

    # ── UW Volatility ────────────────────────────────────

    def _uw_volatility_path(self, ticker: str) -> Path:
        return self._dir / "uw_volatility" / f"{ticker.upper()}.parquet"

    def save_uw_volatility(self, ticker: str, df: pd.DataFrame) -> int:
        return self._save_df(self._uw_volatility_path(ticker), df)

    def load_uw_volatility(self, ticker: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._uw_volatility_path(ticker), _UW_VOLATILITY_COLS, start, end)

    # ── UW Shorts ────────────────────────────────────────

    def _uw_shorts_path(self, ticker: str) -> Path:
        return self._dir / "uw_shorts" / f"{ticker.upper()}.parquet"

    def save_uw_shorts(self, ticker: str, df: pd.DataFrame) -> int:
        return self._save_df(self._uw_shorts_path(ticker), df)

    def load_uw_shorts(self, ticker: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._uw_shorts_path(ticker), _UW_SHORTS_COLS, start, end)

    # ── UW ETF Holdings (per-ETF, ADR-004) ──────────────
    # NB: ticker here is the ETF symbol (XLK, SPY, ...). One row per
    # holding inside that ETF, snapshotted by date.

    def _uw_etf_holdings_path(self, etf: str) -> Path:
        return self._dir / "uw_etf_holdings" / f"{etf.upper()}.parquet"

    def save_uw_etf_holdings(self, etf: str, df: pd.DataFrame) -> int:
        return self._save_df(self._uw_etf_holdings_path(etf), df)

    def load_uw_etf_holdings(self, etf: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._uw_etf_holdings_path(etf), _UW_ETF_HOLDINGS_COLS, start, end)

    # ── UW Insider Ticker-Flow (per-ticker daily aggregates, ADR-004) ──

    def _uw_insider_flow_path(self, ticker: str) -> Path:
        return self._dir / "uw_insider_flow" / f"{ticker.upper()}.parquet"

    def save_uw_insider_flow(self, ticker: str, df: pd.DataFrame) -> int:
        return self._save_df(self._uw_insider_flow_path(ticker), df)

    def load_uw_insider_flow(self, ticker: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._uw_insider_flow_path(ticker), _UW_INSIDER_FLOW_COLS, start, end)

    # ── FMP Forward Calendars (cross-ticker, ADR-004) ──
    # Three separate files since dividends/splits/ipos have distinct
    # schemas and update at different cadences.

    def _fmp_dividends_calendar_path(self) -> Path:
        return self._dir / "fmp_calendars" / "dividends.parquet"

    def save_fmp_dividends_calendar(self, df: pd.DataFrame) -> int:
        return self._save_df(self._fmp_dividends_calendar_path(), df)

    def load_fmp_dividends_calendar(self, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._fmp_dividends_calendar_path(), _FMP_DIVIDENDS_COLS, start, end)

    def _fmp_splits_calendar_path(self) -> Path:
        return self._dir / "fmp_calendars" / "splits.parquet"

    def save_fmp_splits_calendar(self, df: pd.DataFrame) -> int:
        return self._save_df(self._fmp_splits_calendar_path(), df)

    def load_fmp_splits_calendar(self, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._fmp_splits_calendar_path(), _FMP_SPLITS_COLS, start, end)

    def _fmp_ipos_calendar_path(self) -> Path:
        return self._dir / "fmp_calendars" / "ipos.parquet"

    def save_fmp_ipos_calendar(self, df: pd.DataFrame) -> int:
        return self._save_df(self._fmp_ipos_calendar_path(), df)

    def load_fmp_ipos_calendar(self, start=None, end=None) -> pd.DataFrame:
        return self._load_df(self._fmp_ipos_calendar_path(), _FMP_IPOS_COLS, start, end)

    # ── SEC EDGAR 8-K events (per-ticker, ADR-004) ──

    def _sec_8k_path(self, ticker: str) -> Path:
        return self._dir / "sec_8k" / f"{ticker.upper()}.parquet"

    def save_sec_8k_events(self, ticker: str, df: pd.DataFrame) -> int:
        # 8-K filings dedup by accession_number (a ticker can file multiple
        # 8-Ks on the same day). filing_date drives sort.
        return self._save_df(
            self._sec_8k_path(ticker),
            df,
            dedup_col=["filing_date", "accession_number"],
        )

    def load_sec_8k_events(self, ticker: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(
            self._sec_8k_path(ticker),
            _SEC_8K_COLS,
            start,
            end,
            date_col="filing_date",
        )

    # ── SEC EDGAR Schedule 13D filings (per-ticker, ADR-004) ──

    def _sec_13d_path(self, ticker: str) -> Path:
        return self._dir / "sec_13d" / f"{ticker.upper()}.parquet"

    def save_sec_13d_filings(self, ticker: str, df: pd.DataFrame) -> int:
        return self._save_df(
            self._sec_13d_path(ticker),
            df,
            dedup_col=["filing_date", "accession_number"],
        )

    def load_sec_13d_filings(self, ticker: str, start=None, end=None) -> pd.DataFrame:
        return self._load_df(
            self._sec_13d_path(ticker),
            _SEC_13D_COLS,
            start,
            end,
            date_col="filing_date",
        )

    # ── Finnhub Earnings Calendar (cross-ticker, ADR-004) ──

    def _finnhub_earnings_calendar_path(self) -> Path:
        return self._dir / "finnhub_earnings" / "calendar.parquet"

    def save_finnhub_earnings_calendar(self, df: pd.DataFrame) -> int:
        return self._save_df(self._finnhub_earnings_calendar_path(), df)

    def load_finnhub_earnings_calendar(self, start=None, end=None) -> pd.DataFrame:
        return self._load_df(
            self._finnhub_earnings_calendar_path(), _FINNHUB_EARNINGS_COLS, start, end
        )

    # ── Delistings (cross-ticker corporate-action feed) ────

    def _delistings_path(self) -> Path:
        return self._dir / "delistings" / "delisted_companies.parquet"

    def save_delistings(self, df: pd.DataFrame) -> int:
        """Merge-save the FMP delisted-companies feed, deduped by ``symbol``.

        Later rows win, so a re-fetch that corrects a ``delistedDate`` replaces
        the earlier value instead of accumulating duplicates.
        """
        return self._save_df(self._delistings_path(), df, dedup_col="symbol")

    def load_delistings(self) -> pd.DataFrame:
        """The raw delisting feed; empty frame when it has never been fetched."""
        return self._load_df(
            self._delistings_path(), _DELISTING_COLS, convert_date=False
        )

    def delisted_map(self, as_of: date | None = None) -> dict[str, date | None]:
        """``{symbol: delisted_date}`` for symbols the vendor says stopped trading.

        ``as_of`` makes the answer POINT-IN-TIME: only delistings dated on or
        before it are returned, so a backtest never drops a name that was still
        trading on its reference date.

        Rows whose ``delistedDate`` doesn't parse map to ``None`` and appear ONLY
        in the live view (``as_of=None``). They are a real vendor statement, so
        the live cross-section should honour them, but they cannot be placed on a
        timeline — including them in a dated query would backdate a delisting of
        unknown vintage across the whole history.

        Fail-soft: an unreadable feed yields ``{}`` (the gate then falls back to
        staleness + the curated bootstrap, and never invents a delisting).
        """
        try:
            df = self.load_delistings()
        except Exception:
            logger.warning("delisted_map: feed unreadable at %s", self._delistings_path())
            return {}
        if df.empty or "symbol" not in df.columns:
            return {}

        out: dict[str, date | None] = {}
        raw_dates = (
            pd.to_datetime(df["delistedDate"], errors="coerce", utc=True)
            if "delistedDate" in df.columns
            else pd.Series([pd.NaT] * len(df))
        )
        for symbol, ts in zip(df["symbol"], raw_dates, strict=False):
            key = str(symbol).strip().upper()
            if not key:
                continue
            if pd.isna(ts):
                if as_of is None:
                    out[key] = None
                continue
            d = ts.date()
            if as_of is not None and d > as_of:
                continue
            out[key] = d
        return out

    def price_freshness(self, tickers: list[str]) -> dict[str, date | None]:
        """``{ticker: newest bar date}``; ``None`` when there is no usable file.

        Reads only the ``date`` column, and takes the MAX rather than the last
        row, so an unsorted or appended-out-of-order parquet still reports the
        true newest bar. ``None`` means "no price data at all" — deliberately
        distinct from "old price data", because the two have different causes
        (never fetched vs stopped updating) and only the second is evidence of
        anything.
        """
        out: dict[str, date | None] = {}
        for ticker in tickers:
            path = self._price_path(ticker)
            if not path.exists():
                out[ticker] = None
                continue
            try:
                df = pd.read_parquet(path, columns=["date"])
            except Exception:
                logger.warning("price_freshness: unreadable price file %s", path)
                out[ticker] = None
                continue
            if df.empty:
                out[ticker] = None
                continue
            ts = pd.to_datetime(df["date"], errors="coerce", utc=True).max()
            out[ticker] = None if pd.isna(ts) else ts.date()
        return out

    # ── Utility ────────────────────────────────────────────

    def has_data(self, ticker: str, data_type: str) -> bool:
        """Check if data exists for a ticker and data type.

        Args:
            ticker: Stock ticker symbol.
            data_type: One of "prices", "fundamentals", "analyses",
                       "insider", "earnings", "news", "institutional",
                       "short_interest", "estimates", "filings",
                       "transcripts", "options_flow", "congressional",
                       "price_targets", "financial_scores", "grades",
                       "growth", "peers", "dark_pool",
                       "uw_flow", "uw_congressional",
                       "uw_market_tide" (ignores ticker — market-wide).
        """
        path_map = {
            "prices": self._price_path,
            "fundamentals": self._fundamental_path,
            "analyses": self._analysis_path,
            "insider": self._insider_path,
            "earnings": self._earnings_path,
            "news": self._news_path,
            "institutional": self._institutional_path,
            "short_interest": self._short_interest_path,
            "estimates": self._estimates_path,
            "filings": self._filing_meta_path,
            "transcripts": self._transcript_path,
            "options_flow": self._options_flow_path,
            "congressional": self._congressional_path,
            "price_targets": self._price_target_path,
            "financial_scores": self._financial_score_path,
            "grades": self._grades_path,
            "growth": self._growth_path,
            "cash_flow": self._cash_flow_path,
            "peers": self._peers_path,
            "dark_pool": self._dark_pool_path,
            "uw_flow": self._uw_flow_path,
            "uw_congressional": self._uw_congressional_path,
            "uw_market_tide": lambda _t: self._uw_market_tide_path(),
            "fmp_value": self._fmp_value_path,
            "uw_insider": self._uw_insider_path,
            "uw_greeks": self._uw_greeks_path,
            "uw_volatility": self._uw_volatility_path,
            "uw_shorts": self._uw_shorts_path,
        }
        path_fn = path_map.get(data_type)
        if path_fn is None:
            raise ValueError(f"Unknown data_type: {data_type!r}. Valid: {list(path_map)}")
        return path_fn(ticker).exists()
