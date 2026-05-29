"""Reward bundle + eval-panel builder for the Claude equity-analyst prompt.

Fitness = **Rank IC of ``overall_conviction`` vs forward returns** over a frozen
historical panel. The panel is replayed from on-disk equities data:

* ``data/equities/news/<T>.parquet``  — persisted news text (title + description).
* ``data/equities/prices/<T>.parquet`` — close prices → forward returns.
* (filing text is **not** persisted — only a SEC URL — so the analyst runs with
  ``filing_text=""``; fetching filing bodies at panel-build time is a future
  enhancement.)

Build the panel once (``sibyl optimize build-panel equities_analysis_prompts``),
then the optimizer replays each mutated prompt over it — no re-fetch. Reward
fidelity is staged: this standalone conviction IC ranks mutations cheaply; the
full 6-metric tournament gate is the promotion check after a human merges.

Pure/​impure split (a validated Sibyl pattern): :func:`assemble_panel` is pure
(operates on in-memory frames) and unit-tested with synthetic data; :func:`build_panel`
is the thin I/O wrapper that loads parquet and writes the frozen panel.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd

from sibyl.domains.equities.analysis_prompts import AnalysisPrompts
from sibyl.optim.candidate import Trace
from sibyl.optim.evaluator import ScoreResult
from sibyl.optim.gates import StructuralReport
from sibyl.optim.rewards import RewardBundle

logger = logging.getLogger(__name__)

DEFAULT_DATA_REL = "data/equities"
DEFAULT_PANEL_REL = "data/optim/equities_analysis_prompts_eval_panel.parquet"
DEFAULT_HORIZON_DAYS = 60
DEFAULT_MIN_NAMES_PER_DATE = 10
DEFAULT_MAX_NEWS_ITEMS = 12
DEFAULT_NEWS_CHAR_CAP = 4000
DEFAULT_HOLDOUT_FRACTION = 0.3
_SMOKE_N = 5

_PANEL_COLUMNS = [
    "ticker",
    "as_of_date",
    "news_text",
    "filing_text",
    "fundamentals_json",
    "fwd_return",
    "horizon_days",
]


@dataclass(frozen=True)
class EvalRecord:
    """One (ticker, as-of date) eval item: inputs to replay + the forward-return label."""

    ticker: str
    as_of_date: str  # ISO date — also the IC cross-section key
    news_text: str
    fwd_return: float
    filing_text: str = ""
    fundamentals: dict[str, Any] = field(default_factory=dict)
    horizon_days: int = DEFAULT_HORIZON_DAYS


class _AnalystProtocol(Protocol):
    def analyze_stock(
        self,
        ticker: str,
        filing_text: str = "",
        news_text: str = "",
        fundamentals: dict | None = None,
        company_name: str = "",
    ) -> Any: ...


AnalystFactory = Callable[[AnalysisPrompts], _AnalystProtocol]


def prompts_from_value(value: dict[str, str]) -> AnalysisPrompts:
    """Map the optimizer's symbol→text dict to an :class:`AnalysisPrompts`."""
    return AnalysisPrompts(
        system=value["EQUITY_ANALYSIS_SYSTEM_PROMPT"],
        filing_fields=value["_FILING_FIELDS"],
        news_fields=value["_NEWS_FIELDS"],
        composite_fields=value["_COMPOSITE_FIELDS"],
    )


# ── panel assembly (pure) ──────────────────────────────────────────────


def _fwd_return(prices: pd.DataFrame, as_of: pd.Timestamp, horizon_days: int) -> float | None:
    """close at first trading day >= as_of+horizon, over close at last day <= as_of."""
    at = prices[prices["date"] <= as_of]
    after = prices[prices["date"] >= as_of + pd.Timedelta(days=horizon_days)]
    if at.empty or after.empty:
        return None
    base = float(at.iloc[-1]["close"])
    fwd = float(after.iloc[0]["close"])
    if base <= 0:
        return None
    return fwd / base - 1.0


def _news_text(news: pd.DataFrame, as_of: pd.Timestamp, *, max_items: int, char_cap: int) -> str:
    prior = news[news["date"] <= as_of].sort_values("date").tail(max_items)
    if prior.empty:
        return ""
    parts = []
    for _, row in prior.iterrows():
        title = str(row.get("title", "") or "").strip()
        desc = str(row.get("description", "") or "").strip()
        line = f"{title}. {desc}".strip()
        if line and line != ".":
            parts.append(line)
    return "\n".join(parts)[:char_cap]


def assemble_panel(
    *,
    prices: dict[str, pd.DataFrame],
    news: dict[str, pd.DataFrame],
    as_of_dates: Sequence[pd.Timestamp],
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    min_names_per_date: int = DEFAULT_MIN_NAMES_PER_DATE,
    max_news_items: int = DEFAULT_MAX_NEWS_ITEMS,
    news_char_cap: int = DEFAULT_NEWS_CHAR_CAP,
    fundamentals: dict[str, dict[str, Any]] | None = None,
) -> list[EvalRecord]:
    """Build eval records from in-memory price/news frames (pure, no I/O).

    A record needs both a forward return (price at as_of and at as_of+horizon) and
    non-empty news as of the date. Dates with fewer than ``min_names_per_date``
    qualifying tickers are dropped (Rank IC needs a populated cross-section).
    """
    fundamentals = fundamentals or {}
    by_date: dict[str, list[EvalRecord]] = {}
    tickers = sorted(set(prices) & set(news))
    for as_of in as_of_dates:
        key = as_of.date().isoformat()
        for ticker in tickers:
            pdf, ndf = prices[ticker], news[ticker]
            ret = _fwd_return(pdf, as_of, horizon_days)
            if ret is None:
                continue
            text = _news_text(ndf, as_of, max_items=max_news_items, char_cap=news_char_cap)
            if not text:
                continue
            by_date.setdefault(key, []).append(
                EvalRecord(
                    ticker=ticker,
                    as_of_date=key,
                    news_text=text,
                    fwd_return=ret,
                    fundamentals=fundamentals.get(ticker, {}),
                    horizon_days=horizon_days,
                )
            )
    records: list[EvalRecord] = []
    for key in sorted(by_date):
        rows = by_date[key]
        if len(rows) >= min_names_per_date:
            records.extend(rows)
        else:
            logger.info("assemble_panel: dropping %s (only %d names)", key, len(rows))
    return records


# ── panel <-> dataframe + hashing ──────────────────────────────────────


def records_to_df(records: Sequence[EvalRecord]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "ticker": r.ticker,
                "as_of_date": r.as_of_date,
                "news_text": r.news_text,
                "filing_text": r.filing_text,
                "fundamentals_json": json.dumps(r.fundamentals, default=str),
                "fwd_return": r.fwd_return,
                "horizon_days": r.horizon_days,
            }
            for r in records
        ],
        columns=_PANEL_COLUMNS,
    )


def df_to_records(df: pd.DataFrame) -> list[EvalRecord]:
    out = []
    for _, row in df.iterrows():
        fund = row.get("fundamentals_json") or "{}"
        out.append(
            EvalRecord(
                ticker=str(row["ticker"]),
                as_of_date=str(row["as_of_date"]),
                news_text=str(row["news_text"] or ""),
                filing_text=str(row.get("filing_text") or ""),
                fundamentals=json.loads(fund) if isinstance(fund, str) else {},
                fwd_return=float(row["fwd_return"]),
                horizon_days=int(row["horizon_days"]),
            )
        )
    return out


def panel_hash(records: Sequence[EvalRecord]) -> str:
    keys = sorted(f"{r.ticker}@{r.as_of_date}:{r.fwd_return:.6f}" for r in records)
    return hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()[:12]


# ── eval / holdout split ───────────────────────────────────────────────


def split_by_date(
    records: Sequence[EvalRecord], *, holdout_fraction: float
) -> tuple[list[EvalRecord], list[EvalRecord]]:
    """Split records into (train, holdout) by date — latest dates held out (no lookahead)."""
    dates = sorted({r.as_of_date for r in records})
    if len(dates) < 2:
        return list(records), []
    n_hold = max(1, round(holdout_fraction * len(dates)))
    holdout_dates = set(dates[-n_hold:])
    train = [r for r in records if r.as_of_date not in holdout_dates]
    holdout = [r for r in records if r.as_of_date in holdout_dates]
    return train, holdout


# ── reward scoring ─────────────────────────────────────────────────────


def _score_records(records: Sequence[EvalRecord], analyst: _AnalystProtocol) -> ScoreResult:
    """Replay the analyst over ``records`` and return Rank IC of conviction vs returns."""
    from sibyl.domains.equities.cross_sectional import compute_rank_ic

    preds: list[float] = []
    rets: list[float] = []
    dates: list[str] = []
    traces: list[Trace] = []
    for r in records:
        analysis = analyst.analyze_stock(
            ticker=r.ticker,
            filing_text=r.filing_text,
            news_text=r.news_text,
            fundamentals=r.fundamentals,
            company_name=r.ticker,
        )
        conviction = getattr(analysis, "overall_conviction", None)
        numeric = float(conviction) if isinstance(conviction, (int, float)) else None
        ok = numeric is not None and 0.0 <= numeric <= 1.0
        value = numeric if ok and numeric is not None else 0.5
        preds.append(value)
        rets.append(r.fwd_return)
        dates.append(r.as_of_date)
        traces.append(
            Trace(
                item_id=f"{r.ticker}@{r.as_of_date}",
                ok=bool(ok),
                score=value,
                detail={} if ok else {"conviction": conviction},
            )
        )
    if not preds:
        return ScoreResult(reward=0.0, traces=())
    result = compute_rank_ic(np.array(preds), np.array(rets), np.array(dates, dtype=object))
    return ScoreResult(reward=float(result.rank_ic), traces=tuple(traces))


def _default_analyst_factory(prompts: AnalysisPrompts) -> _AnalystProtocol:
    """Real analyst with a throwaway cache dir (so prompt variants never share cache)."""
    from sibyl.domains.equities.analysis_cache import EquityAnalysisCacheConfig
    from sibyl.domains.equities.llm_analyst import (
        ClaudeEquityAnalyst,
        ClaudeEquityAnalystConfig,
    )

    cache_dir = tempfile.mkdtemp(prefix="optim_analyst_cache_")
    cfg = ClaudeEquityAnalystConfig(cache_config=EquityAnalysisCacheConfig(cache_dir=cache_dir))
    return ClaudeEquityAnalyst(config=cfg, prompts=prompts)


def build_reward_from_records(
    records: Sequence[EvalRecord],
    *,
    analyst_factory: AnalystFactory | None = None,
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    """Assemble a :class:`RewardBundle` from already-loaded eval records."""
    factory = analyst_factory or _default_analyst_factory
    train, holdout = split_by_date(records, holdout_fraction=holdout_fraction)
    smoke_items = list(train[:_SMOKE_N]) or list(records[:_SMOKE_N])

    def score_fn(value: dict[str, str], items: Sequence[Any]) -> ScoreResult:
        analyst = factory(prompts_from_value(value))
        return _score_records(list(items), analyst)

    def smoke_eval_fn(value: dict[str, str]) -> StructuralReport:
        analyst = factory(prompts_from_value(value))
        n_ok = 0
        failures: list[dict[str, Any]] = []
        for r in smoke_items:
            analysis = analyst.analyze_stock(
                ticker=r.ticker,
                filing_text=r.filing_text,
                news_text=r.news_text,
                fundamentals=r.fundamentals,
                company_name=r.ticker,
            )
            c = getattr(analysis, "overall_conviction", None)
            if isinstance(c, (int, float)) and 0.0 <= float(c) <= 1.0:
                n_ok += 1
            else:
                failures.append({"item": f"{r.ticker}@{r.as_of_date}", "conviction": c})
        return StructuralReport(len(smoke_items), n_ok, tuple(failures))

    return RewardBundle(
        score_fn=score_fn,
        eval_items=train,
        holdout_items=holdout,
        smoke_eval_fn=smoke_eval_fn,
    )


# ── I/O wrappers ───────────────────────────────────────────────────────


def _load_frame(path: Path, cols: list[str]) -> pd.DataFrame | None:
    if not path.is_file():
        return None
    try:
        df = pd.read_parquet(path, columns=cols)
    except Exception as exc:  # noqa: BLE001 — skip unreadable/partial parquet
        logger.warning("equities panel: could not read %s: %s", path, exc)
        return None
    df["date"] = pd.to_datetime(df["date"], utc=True).dt.tz_localize(None)
    return df.sort_values("date")


def _load_frames(data_dir: Path) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    prices: dict[str, pd.DataFrame] = {}
    news: dict[str, pd.DataFrame] = {}
    for p in sorted((data_dir / "prices").glob("*.parquet")):
        df = _load_frame(p, ["date", "close"])
        if df is not None and not df.empty:
            prices[p.stem] = df
    for p in sorted((data_dir / "news").glob("*.parquet")):
        df = _load_frame(p, ["date", "title", "description"])
        if df is not None and not df.empty:
            news[p.stem] = df
    return prices, news


def _default_as_of_dates(
    prices: dict[str, pd.DataFrame], *, horizon_days: int, n_dates: int
) -> list[pd.Timestamp]:
    """Month-end dates with room for a forward window, from the price history."""
    all_dates = pd.concat([df["date"] for df in prices.values()]) if prices else pd.Series([])
    if all_dates.empty:
        return []
    last = all_dates.max() - pd.Timedelta(days=horizon_days + 2)
    first = all_dates.min() + pd.Timedelta(days=30)
    month_ends = pd.date_range(first, last, freq="ME")
    return list(month_ends[-n_dates:])


def build_panel(
    *,
    repo_dir: Path | str,
    data_dir: Path | str | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    n_dates: int = 8,
    min_names_per_date: int = DEFAULT_MIN_NAMES_PER_DATE,
    as_of_dates: Sequence[pd.Timestamp] | None = None,
) -> Path:
    """Load equities data, assemble the eval panel, and freeze it to parquet."""
    repo_dir = Path(repo_dir)
    data = Path(data_dir) if data_dir is not None else repo_dir / DEFAULT_DATA_REL
    prices, news = _load_frames(data)
    if not prices or not news:
        raise FileNotFoundError(
            f"no prices/news parquet under {data} — run from a checkout with data/equities"
        )
    dates = (
        list(as_of_dates)
        if as_of_dates is not None
        else _default_as_of_dates(prices, horizon_days=horizon_days, n_dates=n_dates)
    )
    records = assemble_panel(
        prices=prices,
        news=news,
        as_of_dates=dates,
        horizon_days=horizon_days,
        min_names_per_date=min_names_per_date,
    )
    if not records:
        raise ValueError("assemble_panel produced no records — loosen dates/min_names")
    out = repo_dir / DEFAULT_PANEL_REL
    out.parent.mkdir(parents=True, exist_ok=True)
    records_to_df(records).to_parquet(out, index=False)
    logger.info(
        "build_panel: wrote %d records across %d dates -> %s (hash=%s)",
        len(records),
        len({r.as_of_date for r in records}),
        out,
        panel_hash(records),
    )
    return out


def build_reward(
    *,
    repo_dir: Path | str,
    panel_path: Path | str | None = None,
    analyst_factory: AnalystFactory | None = None,
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    """Load the frozen panel and build the equities-analyst :class:`RewardBundle`."""
    repo_dir = Path(repo_dir)
    path = Path(panel_path) if panel_path is not None else repo_dir / DEFAULT_PANEL_REL
    if not path.is_file():
        raise FileNotFoundError(
            f"eval panel not found at {path} — run `sibyl optimize build-panel "
            f"equities_analysis_prompts` first"
        )
    records = df_to_records(pd.read_parquet(path))
    return build_reward_from_records(
        records, analyst_factory=analyst_factory, holdout_fraction=holdout_fraction
    )


__all__ = [
    "EvalRecord",
    "assemble_panel",
    "build_panel",
    "build_reward",
    "build_reward_from_records",
    "df_to_records",
    "panel_hash",
    "prompts_from_value",
    "records_to_df",
    "split_by_date",
]
