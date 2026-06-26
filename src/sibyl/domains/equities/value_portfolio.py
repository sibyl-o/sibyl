"""Value portfolio construction for buy-and-hold investing.

Takes model cross-sectional rankings and produces a concentrated, quality-filtered,
sector-diversified portfolio suitable for quarterly rebalancing.

Supports:
- Equal-weight or conviction-weighted (score-proportional with caps)
- Regime-conditional exposure (scale down in bear markets, hold cash/VTI)

Usage:
    builder = ValuePortfolioBuilder()
    portfolio = builder.build(
        scores={"AAPL": 0.85, "MSFT": 0.78, ...},
        quality_data={"AAPL": {"piotroski_f": 7, "altman_z": 4.2}, ...},
        sector_map={"AAPL": "Technology", "MSFT": "Technology", ...},
        regime_state=0,  # 0=bear, 1=neutral, 2=bull
    )
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def _sector_pooling_enabled() -> bool:
    """SIBYL_EQUITIES_SECTOR_POOLING — nudge the value-portfolio ranking toward
    names with a credibly-positive brms sector-pooled alpha posterior. Dark by
    default; no-op without a posterior, so v7 selection is byte-identical when
    off. (workstream-4)"""
    import os

    return os.environ.get("SIBYL_EQUITIES_SECTOR_POOLING", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _apply_pooled_alpha_tilt(
    ranked: list[tuple[str, float]],
    pooled_alpha: Any,
    *,
    strength: float,
) -> list[tuple[str, float]]:
    """Blend the model-score ranking with a sector-pooled alpha prior in RANK
    space (unit-safe — never adds return-units to LightGBM scores).

    ``pooled_alpha`` is any provider with ``.get(ticker) -> (mean, confidence)``
    or ``None``. Per ticker: ``adj_rank = (1-w)*raw_rank + w*prior_rank`` with
    ``w = strength*confidence``. A ticker with no posterior (or zero confidence)
    gets ``w=0`` → its order is unchanged, so the tilt only moves names with a
    confident pooled prior. Returns the re-sorted ``[(ticker, score), ...]``.
    """
    n = len(ranked)
    if n < 2 or pooled_alpha is None:
        return ranked
    tickers = [t for t, _ in ranked]
    raw_rank = {t: float(i) for i, t in enumerate(tickers)}  # 0 = best (already desc)

    prior_val: dict[str, float] = {}
    conf: dict[str, float] = {}
    for t in tickers:
        info = pooled_alpha.get(t)
        if info is None:
            continue
        mean, c = float(info[0]), float(info[1])
        if c <= 0.0:
            continue
        prior_val[t] = mean
        conf[t] = max(0.0, min(1.0, c))
    if not prior_val:
        return ranked

    by_prior = sorted(prior_val, key=lambda t: prior_val[t], reverse=True)
    k = len(by_prior)
    prior_rank = {t: (i / max(k - 1, 1)) * (n - 1) for i, t in enumerate(by_prior)}

    score_by_ticker = dict(ranked)
    adj: dict[str, float] = {}
    for t in tickers:
        if t in prior_rank:
            w = strength * conf[t]
            adj[t] = (1.0 - w) * raw_rank[t] + w * prior_rank[t]
        else:
            adj[t] = raw_rank[t]  # zero tilt
    return sorted(((t, score_by_ticker[t]) for t in tickers), key=lambda x: adj[x[0]])


@dataclass
class ValuePortfolioConfig:
    """Configuration for value portfolio construction."""

    n_positions: int = 20
    max_sector_pct: float = 0.25
    min_piotroski_f: int = 5
    min_altman_z: float = 2.0
    rebalance_threshold: float = 0.15
    equal_weight: bool = True
    max_position_weight: float = 0.10
    min_position_weight: float = 0.02
    # Keyed by HMMRegimeDetector convention 0=bear, 1=neutral, 2=bull: smallest
    # exposure in bear, full in bull. (A prior default had these inverted.)
    regime_exposure: dict[int, float] = field(default_factory=lambda: {0: 0.5, 1: 0.8, 2: 1.0})
    # workstream-4: max rank-space mixing weight for the sector-pooled alpha tilt
    # (only applied under SIBYL_EQUITIES_SECTOR_POOLING with a confident posterior).
    pooling_strength: float = 0.3


@dataclass
class ValuePortfolio:
    """Output of portfolio construction."""

    holdings: dict[str, float]  # ticker -> weight (sums to ≤ 1.0)
    scores: dict[str, float]  # ticker -> model score (for selected tickers)
    excluded_quality: list[str]  # tickers excluded by quality filter
    excluded_sector: list[str]  # tickers excluded by sector cap
    n_candidates: int  # total tickers scored
    cash_weight: float = 0.0  # fraction held as cash/benchmark
    regime_state: int | None = None  # 0=bear, 1=neutral, 2=bull


class ValuePortfolioBuilder:
    """Construct a concentrated value portfolio from model rankings."""

    def __init__(self, config: ValuePortfolioConfig | None = None) -> None:
        self.config = config or ValuePortfolioConfig()

    def build(
        self,
        scores: dict[str, float],
        quality_data: dict[str, dict] | None = None,
        sector_map: dict[str, str] | None = None,
        regime_state: int | None = None,
        pooled_alpha: Any = None,
    ) -> ValuePortfolio:
        """Build portfolio from model scores.

        Args:
            scores: ticker -> model score (higher = better expected return).
            quality_data: ticker -> dict with 'piotroski_f' and 'altman_z' keys.
            sector_map: ticker -> GICS sector name.
            regime_state: 0=bear, 1=neutral, 2=bull. When provided,
                scales portfolio exposure down in adverse regimes.

        Returns:
            ValuePortfolio with holdings, excluded tickers, and metadata.
        """
        cfg = self.config
        quality_data = quality_data or {}
        sector_map = sector_map or {}

        # Step 1: Quality filter
        #
        # Fail-loud when too many candidates are missing quality data.
        # Previously any missing pf/az was silently treated as "pass" — if
        # the FMP financial_scores endpoint was down, ALL tickers bypassed
        # the Piotroski/Altman gate, running with a weaker quality floor.
        n_missing_quality = sum(
            1
            for t in scores
            if t not in quality_data
            or (
                quality_data.get(t, {}).get("piotroski_f") is None
                and quality_data.get(t, {}).get("altman_z") is None
            )
        )
        quality_coverage = 1.0 - n_missing_quality / len(scores) if scores else 1.0
        if scores and quality_coverage < 0.80:
            import logging as _logging

            _logger = _logging.getLogger(__name__)
            _logger.warning(
                "Quality filter coverage degraded: %.0f%% of %d tickers "
                "have quality data. Piotroski/Altman gates skipped for the "
                "%d missing tickers. Check FMP financial_scores ingestion.",
                quality_coverage * 100,
                len(scores),
                n_missing_quality,
            )

        excluded_quality = []
        candidates = {}
        for ticker, score in scores.items():
            qd = quality_data.get(ticker, {})
            pf = qd.get("piotroski_f")
            az = qd.get("altman_z")

            if pf is not None and pf < cfg.min_piotroski_f:
                excluded_quality.append(ticker)
                continue
            if az is not None and az < cfg.min_altman_z:
                excluded_quality.append(ticker)
                continue

            candidates[ticker] = score

        # Step 2: Rank by model score (descending)
        ranked = sorted(candidates.items(), key=lambda x: x[1], reverse=True)
        # workstream-4 (dark, SIBYL_EQUITIES_SECTOR_POOLING): nudge the ranking
        # toward names with a credibly-positive sector-pooled alpha posterior, in
        # RANK space (unit-safe). No-op when off or no posterior → byte-identical v7.
        if pooled_alpha is not None and _sector_pooling_enabled():
            ranked = _apply_pooled_alpha_tilt(ranked, pooled_alpha, strength=cfg.pooling_strength)

        # Step 3: Select top-N with sector diversification
        selected: list[tuple[str, float]] = []
        excluded_sector: list[str] = []
        sector_counts: dict[str, int] = {}
        max_per_sector = max(1, int(cfg.n_positions * cfg.max_sector_pct))

        for ticker, score in ranked:
            if len(selected) >= cfg.n_positions:
                break
            sector = sector_map.get(ticker, "Unknown")
            count = sector_counts.get(sector, 0)
            if count >= max_per_sector:
                excluded_sector.append(ticker)
                continue
            selected.append((ticker, score))
            sector_counts[sector] = count + 1

        # Step 4: Assign weights
        if not selected:
            holdings: dict[str, float] = {}
        elif cfg.equal_weight:
            weight = 1.0 / len(selected)
            holdings = {t: weight for t, _ in selected}
        else:
            # Conviction-weighted with caps.
            # Previously softmax without temperature collapsed to top-1
            # concentration (LambdaRank scores can span 10-20+ units —
            # exp() of that crushes rest to ~0). After clip+renorm the
            # output was effectively equal-weight, defeating the point.
            # Temperature-scale by the score range so softmax meaningfully
            # differentiates without saturating.
            raw_scores = np.array([s for _, s in selected])
            score_range = float(np.max(raw_scores) - np.min(raw_scores))
            # Target effective temperature of ~2 standard deviations across
            # the spread — gives top name ~3-5× weight of bottom name.
            temperature = max(1.0, score_range / 2.0)
            exp_scores = np.exp((raw_scores - np.max(raw_scores)) / temperature)
            weights = exp_scores / exp_scores.sum()

            # Clip to [min, max] and renormalize
            weights = np.clip(weights, cfg.min_position_weight, cfg.max_position_weight)
            weights = weights / weights.sum()

            holdings = {t: float(w) for (t, _), w in zip(selected, weights)}

        # Step 5: Regime-conditional exposure
        cash_weight = 0.0
        if regime_state is not None and regime_state in cfg.regime_exposure:
            multiplier = cfg.regime_exposure[regime_state]
            if multiplier < 1.0:
                cash_weight = 1.0 - multiplier
                holdings = {t: w * multiplier for t, w in holdings.items()}

        selected_scores = {t: s for t, s in selected}

        logger.info(
            "Value portfolio: %d holdings from %d candidates "
            "(%d excluded quality, %d excluded sector cap, "
            "regime=%s, cash=%.0f%%)",
            len(holdings),
            len(scores),
            len(excluded_quality),
            len(excluded_sector),
            regime_state,
            cash_weight * 100,
        )

        return ValuePortfolio(
            holdings=holdings,
            scores=selected_scores,
            excluded_quality=excluded_quality,
            excluded_sector=excluded_sector,
            n_candidates=len(scores),
            cash_weight=cash_weight,
            regime_state=regime_state,
        )

    def should_rebalance(
        self,
        current_holdings: dict[str, float],
        new_scores: dict[str, float],
    ) -> bool:
        """Check if portfolio should be rebalanced based on rank changes.

        Returns True if any current holding has dropped below the rebalance
        threshold in the new rankings.
        """
        if not current_holdings or not new_scores:
            return True

        ranked = sorted(new_scores.items(), key=lambda x: x[1], reverse=True)
        n = len(ranked)
        rank_pct = {t: i / n for i, (t, _) in enumerate(ranked)}

        for ticker in current_holdings:
            pct = rank_pct.get(ticker, 1.0)
            if pct > self.config.rebalance_threshold + (self.config.n_positions / n):
                return True

        return False

    # ------------------------------------------------------------------ #
    #  Item 15: Tax-loss harvesting candidates                           #
    # ------------------------------------------------------------------ #

    @staticmethod
    def harvest_candidates(
        holdings: dict[str, float],
        cost_basis: dict[str, float],
        current_prices: dict[str, float],
        min_loss_pct: float = 0.05,
    ) -> list[dict]:
        """Identify tax-loss harvesting candidates.

        Args:
            holdings: ticker -> weight
            cost_basis: ticker -> average cost per share
            current_prices: ticker -> current price
            min_loss_pct: minimum loss % to flag for harvest

        Returns:
            List of dicts with ticker, loss_pct, unrealized_loss info.
        """
        candidates = []
        for ticker in holdings:
            basis = cost_basis.get(ticker)
            price = current_prices.get(ticker)
            if basis and price and basis > 0:
                loss_pct = (price - basis) / basis
                if loss_pct < -min_loss_pct:
                    candidates.append(
                        {
                            "ticker": ticker,
                            "loss_pct": round(loss_pct, 4),
                            "basis": basis,
                            "current": price,
                        }
                    )
        return sorted(candidates, key=lambda x: x["loss_pct"])

    # ------------------------------------------------------------------ #
    #  Item 17: Anti-behavioral-bias guardrails                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def check_behavioral_guardrails(
        current_holdings: dict[str, float],
        proposed_holdings: dict[str, float],
        *,
        max_turnover: float = 0.50,
        min_hold_periods: int = 2,
        hold_periods_elapsed: int = 0,
    ) -> dict[str, str]:
        """Check proposed rebalance against behavioral bias guardrails.

        Returns dict of warning_type -> message for any violations.
        Implements Barber & Odean (2000) anti-overtrading protections.
        """
        warnings: dict[str, str] = {}

        # Guardrail 1: Overtrading check
        all_tickers = set(current_holdings) | set(proposed_holdings)
        if all_tickers:
            turnover = (
                sum(
                    abs(proposed_holdings.get(t, 0) - current_holdings.get(t, 0))
                    for t in all_tickers
                )
                / 2.0
            )
            if turnover > max_turnover:
                warnings["overtrading"] = (
                    f"Turnover {turnover:.0%} exceeds {max_turnover:.0%} limit. "
                    "Consider reducing changes to avoid overtrading bias."
                )

        # Guardrail 2: Minimum hold period
        if hold_periods_elapsed < min_hold_periods:
            warnings["premature_rebalance"] = (
                f"Only {hold_periods_elapsed} periods since last rebalance "
                f"(minimum {min_hold_periods}). Value signals need time to play out."
            )

        # Guardrail 3: Disposition effect check
        # Flag if selling winners while holding losers
        sold = set(current_holdings) - set(proposed_holdings)
        kept = set(current_holdings) & set(proposed_holdings)
        if sold and kept:
            warnings["disposition_check"] = (
                f"Dropping {len(sold)} positions. Verify you're not "
                "selling winners too early (disposition effect)."
            )

        return warnings


@dataclass
class ScoreResult:
    """Cross-sectional model scores over the universe + quality/sector context.

    The shared output of :func:`score_universe`, consumed by both the ``rank``
    CLI and the live :class:`EquitiesValueRebalanceStrategy`. Feeding these into
    ``ValuePortfolioBuilder.build`` yields the target portfolio.
    """

    scores: dict[str, float]  # ticker -> model score (higher = better)
    quality_data: dict[str, dict]  # ticker -> {piotroski_f, altman_z, ...}
    sector_map: dict[str, str]  # ticker -> GICS sector
    latest_close: dict[str, float]  # ticker -> most recent close (dollars), for MTM


def score_universe(
    model_dir: str,
    *,
    include_adrs: bool = False,
    store: Any = None,
    universe: Any = None,
    extractor: Any = None,
) -> ScoreResult:
    """Load a v7-style equities model and score the whole universe.

    The cross-sectional scoring core for the per-cycle rebalance strategy. It
    mirrors ``cli.equities_cli.rank_impl``'s scoring loop (load model → per-ticker
    extract → predict → collect quality/sector); LambdaRank is cross-sectional, so
    a name's score is only meaningful when the full universe is scored together,
    which this does in one batch. (rank_impl keeps its own inline copy for the CLI
    table; keep the two loops in sync if either changes.)

    Returns a :class:`ScoreResult`. Raises ``FileNotFoundError`` if the model
    artifacts are missing (callers decide whether to fall back). Tickers with
    insufficient price history or extraction errors are skipped, not fatal.
    """
    import json
    from pathlib import Path

    import pandas as pd

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    model_path = Path(model_dir)
    model_file = model_path / "model.json"
    feature_names_path = model_path / "feature_names.json"
    if not model_file.exists() or not feature_names_path.exists():
        raise FileNotFoundError(f"equities model artifacts missing in {model_dir}")

    metadata_path = model_path / "metadata.json"
    model_type = "xgboost"
    if metadata_path.exists():
        with open(metadata_path) as f:
            model_type = json.load(f).get("model_type", "xgboost")

    if model_type == "lambdarank":
        import lightgbm as lgb

        model = lgb.Booster(model_file=str(model_file))
    else:
        import xgboost as xgb

        model = xgb.XGBRegressor()
        model.load_model(str(model_file))

    with open(feature_names_path) as f:
        feature_names = json.load(f)

    store = store or EquityDataStore()
    universe = universe or EquityUniverse(include_adrs=include_adrs)
    extractor = extractor or EquitiesFeatureExtractor()
    tickers = universe.get_tickers()
    sector_map = dict(getattr(universe, "sector_map", {}))

    # This loop builds the model vector DIRECTLY from extractor.extract, which
    # does not compute gkx_* (~28% of v7 importance) or the earnings-event
    # features — so without this they serve as NaN (the present-at-train /
    # NaN-at-serve skew). The shared helper computes both, identically to the
    # Festina batch scorer. SPY loaded once for gkx market-relative features.
    from sibyl.domains.equities.serving_features import apply_serving_features, load_spy_prices

    spy_prices = load_spy_prices(store)

    scores: dict[str, float] = {}
    quality_data: dict[str, dict] = {}
    latest_close: dict[str, float] = {}

    for ticker in tickers:
        prices = store.load_prices(ticker)
        if prices.empty or len(prices) < 30:
            continue
        try:
            latest_close[ticker] = float(prices["close"].iloc[-1])
        except Exception:  # noqa: BLE001 — malformed price frame, skip MTM
            continue

        fundamentals = store.load_fundamentals(ticker)
        fund_dict = None
        fund_history = None
        if not fundamentals.empty:
            fund_sorted = fundamentals.sort_values("date")
            fund_dict = fund_sorted.iloc[-1].to_dict()
            if len(fund_sorted) >= 2:
                fund_history = fund_sorted.to_dict("records")

        try:
            features = extractor.extract(
                prices=prices,
                fundamentals=fund_dict,
                fundamentals_history=fund_history,
            )
            apply_serving_features(
                features,
                prices=prices,
                fund_dict=fund_dict,
                ticker=ticker,
                spy_prices=spy_prices,
                store=store,
            )
            feature_vec = pd.DataFrame(
                [{fn: features.get(fn, float("nan")) for fn in feature_names}]
            )
            scores[ticker] = float(model.predict(feature_vec)[0])
        except Exception:  # noqa: BLE001 — per-ticker extraction/predict failures are non-fatal
            continue

        qd: dict[str, object] = {}
        if fund_dict:
            for k in ("pe", "roic", "fcf_yield"):
                v = fund_dict.get(k)
                if v is not None:
                    qd[k] = v
        fs_df = store.load_financial_scores(ticker)
        if not fs_df.empty:
            latest = fs_df.sort_values("date").iloc[-1]
            for src, dst in (("piotroski_f", "piotroski_f"), ("altman_z", "altman_z")):
                v = latest.get(src)
                if v is not None:
                    qd[dst] = v
        quality_data[ticker] = qd

    return ScoreResult(
        scores=scores,
        quality_data=quality_data,
        sector_map=sector_map,
        latest_close=latest_close,
    )
