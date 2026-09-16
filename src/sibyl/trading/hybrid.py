"""
Hybrid trading strategy: market making + directional in a single engine.

Routes market updates to the appropriate mode based on edge magnitude:

    |edge| >= directional_threshold  ->  One-sided directional signal
    |edge| <  directional_threshold  ->  Two-sided MM quotes

This captures the best of both worlds:
- Collect spread when the model sees no strong edge (most of the time)
- Take directional positions when the model sees a real mispricing

Both modes share inventory state -- a directional fill that builds YES
inventory will cause the MM to skew quotes toward selling that inventory.

Domain-agnostic: uses DomainRegistry for contract parsing and model
prediction, same as DirectionalStrategy.

Usage:
    from sibyl.trading.hybrid import HybridStrategy, HybridConfig
    from sibyl.domains.registry import DomainRegistry

    registry = DomainRegistry()
    registry.register(NFLDomainPlugin())

    strategy = HybridStrategy(config=config, registry=registry)
    strategy.set_week(2026, 1)
    signals = await strategy.on_market_data(contract_id, market_data, orderbook)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.directional import CachedPrediction, DirectionalStrategy
from sibyl.trading.market_maker import MarketMaker, MarketMakerConfig
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class HybridConfig(StrategyConfig):
    """Configuration for hybrid MM + directional strategy.

    The hybrid switches between two modes based on edge magnitude:
    - MM mode: |edge| < directional_edge_cents -> two-sided quotes
    - Directional mode: |edge| >= directional_edge_cents -> one-sided bet

    Both modes share inventory and model predictions.
    """

    # Mode switching
    directional_edge_cents: int = 5

    # Market maker sub-config
    mm_config: MarketMakerConfig = field(default_factory=MarketMakerConfig)

    # Directional sizing
    kelly_fraction_cap: float = 0.25
    max_directional_contracts: int = 50
    use_meta_labeling: bool = True
    min_meta_prob: float = 0.40

    # Model
    model_dir: str = "models/production/game_outcome_v2"
    # May be stale in fast markets; tune down for crypto/intraday
    prediction_cache_seconds: int = 300
    bankroll_cents: int = 100_000

    # Baker-McHale shrinkage: effective sample size default when model
    # doesn't provide calibration_n or Venn-ABERS intervals.
    # 2000 avoids zeroing out typical 5-10¢ prediction market edges.
    default_n_effective: float = 2000.0

    # 7-bucket price regime edge multipliers (mirrors DirectionalConfig).
    # When non-empty, adjusts directional_edge_cents by price bucket.
    price_bucket_edges: dict[str, float] = field(
        default_factory=lambda: {
            "0-5": 4.0,
            "5-15": 2.2,
            "15-30": 1.4,
            "30-70": 1.0,
            "70-85": 0.6,
            "85-95": 0.8,
            "95-100": 1.5,
        }
    )

    # Per-domain bucket overrides (mirrors DirectionalConfig).
    domain_price_bucket_overrides: dict[str, dict[str, float]] = field(default_factory=dict)

    # HMM regime-dependent Kelly caps (mirrors DirectionalConfig).
    # Maps regime index (0=bear, 1=neutral, 2=bull) to max Kelly fraction.
    # None = disabled (uses static kelly_fraction_cap).
    regime_kelly_caps: dict[int, float] | None = None


class HybridStrategy(TradingStrategy):
    """Combined market making and directional trading strategy.

    The strategy computes fair value from the model, then decides:
    1. If edge is small (< threshold): pass fair value to internal MM,
       which generates two-sided quotes to capture spread.
    2. If edge is large (>= threshold): generate a one-sided directional
       signal to capture the mispricing.

    The internal MM tracks inventory. Directional fills also update the
    MM's inventory so that subsequent MM quotes properly skew.
    """

    def __init__(
        self,
        config: HybridConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
        model: Any | None = None,
        meta_classifier: Any | None = None,
    ):
        cfg = config or HybridConfig()
        super().__init__(cfg)
        self._config: HybridConfig = cfg

        # Internal market maker
        self._mm = MarketMaker(cfg.mm_config)

        # Domain registry for contract routing
        self._registry = registry

        # Legacy: direct model injection (for testing)
        self._model = model
        self._meta_classifier = meta_classifier

        # Prediction cache: cache_key -> CachedPrediction
        self._prediction_cache: dict[str, CachedPrediction] = {}

        # Context for models
        self._context: dict[str, Any] = {}

        # Phase-1 shadow forecaster sidecar (ADR-023 Option B). None unless
        # LiveTrader.set_shadow_forecaster() attaches one; a bare None-check
        # in _get_prediction is the entire enable/disable switch.
        self._shadow_forecaster: Any = None

        # Track contracts with active directional signals for fill classification
        self._directional_contracts: set[str] = set()

        # Live bankroll: updated by LiveTrader after each equity snapshot.
        self._live_bankroll_cents: int = cfg.bankroll_cents

        # Stats
        self._stats = {
            "directional_signals": 0,
            "mm_signals": 0,
            "directional_fills": 0,
            "mm_fills": 0,
        }

    @property
    def name(self) -> str:
        return "hybrid"

    @property
    def stats(self) -> dict:
        return {
            **self._stats,
            "mm_stats": self._mm.stats,
        }

    @property
    def market_maker(self) -> MarketMaker:
        return self._mm

    def set_context(self, **kwargs: Any) -> None:
        """Set context for model predictions (e.g., season, week)."""
        if kwargs != self._context:
            self._prediction_cache.clear()
            logger.info("Context changed to %s, cleared prediction cache", kwargs)
        self._context = kwargs

    def set_week(self, season: int, week: int) -> None:
        """Set the current season/week. Convenience for NFL compatibility."""
        self.set_context(season=season, week=week)

    def set_shadow_forecaster(self, forecaster: Any) -> None:
        """Attach (or detach, with ``None``) the Phase-1 ShadowForecaster
        sidecar (ADR-023 Option B). Called by ``LiveTrader.set_shadow_forecaster``.
        """
        self._shadow_forecaster = forecaster

    def update_bankroll(self, equity_cents: int) -> None:
        """Update live bankroll for Kelly sizing from current equity."""
        if equity_cents > 0:
            self._live_bankroll_cents = equity_cents

    # ------------------------------------------------------------------
    # Strategy interface
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        await super().on_start()
        await self._mm.on_start()
        if self._registry is None and self._model is None:
            logger.warning(
                "HybridStrategy has no registry or model. "
                "Inject a DomainRegistry or model via the constructor."
            )

    async def on_stop(self) -> None:
        await self._mm.on_stop()
        await super().on_stop()

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Route to MM or directional based on edge magnitude."""
        # Get prediction
        prediction = self._get_prediction(contract_id)
        if prediction is None:
            return []

        fair_value_cents = prediction.probability * 100.0
        confidence = prediction.confidence

        # Get market price
        market_price_cents = self._get_market_price(market_data, orderbook)
        if market_price_cents is None:
            return []

        # Compute edge
        edge_cents = round(fair_value_cents) - market_price_cents

        # Compute price-dependent min edge (bucket-adjusted)
        contract_domain = (prediction.full_output or {}).get("domain")
        if contract_domain is None and self._registry is not None:
            meta = self._registry.parse_contract(contract_id)
            if meta is not None:
                contract_domain = meta.domain
        min_edge = self._compute_effective_min_edge(market_price_cents, domain=contract_domain)

        # Route based on edge magnitude vs bucket-adjusted threshold
        if abs(edge_cents) >= min_edge:
            signals = self._directional_signal(
                contract_id,
                fair_value_cents,
                edge_cents,
                market_price_cents,
                confidence,
                prediction,
            )
            if signals:
                self._directional_contracts.add(contract_id)
                self._stats["directional_signals"] += len(signals)
                logger.info(
                    "HYBRID directional: %s edge=%d fv=%.1f mkt=%d",
                    contract_id,
                    edge_cents,
                    fair_value_cents,
                    market_price_cents,
                )
            for signal in signals:
                signal.domain = contract_domain or ""
                if isinstance(prediction.full_output.get("features"), dict):
                    signal.metadata["prediction_features"] = dict(
                        prediction.full_output["features"]
                    )
                signal.metadata["prediction_domain"] = signal.domain
            return signals
        else:
            self._mm.set_fair_value(contract_id, fair_value_cents, confidence)
            signals = await self._mm.on_market_data(
                contract_id,
                market_data,
                orderbook,
                positions=positions,
            )
            if signals:
                self._stats["mm_signals"] += len(signals)
            for signal in signals:
                signal.domain = contract_domain or ""
                if isinstance(prediction.full_output.get("features"), dict):
                    signal.metadata["prediction_features"] = dict(
                        prediction.full_output["features"]
                    )
                signal.metadata["prediction_domain"] = signal.domain
            return signals

    async def on_fill(self, contract_id: str, side: str, price_cents: int, quantity: int) -> None:
        """Forward fills to MM for inventory tracking."""
        await self._mm.on_fill(contract_id, side, price_cents, quantity)

        # Classify fill by checking whether this contract has a pending
        # directional signal.  Quantity heuristic is unreliable: a directional
        # order may happen to match mm_config.quote_size.
        is_directional = contract_id in getattr(self, "_directional_contracts", set())
        key = "directional_fills" if is_directional else "mm_fills"
        self._stats[key] += 1

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def _get_prediction(self, contract_id: str) -> CachedPrediction | None:
        """Get or compute a cached prediction for this contract."""
        cache_key = contract_id
        cached = self._prediction_cache.get(cache_key)
        if cached is not None:
            age = (datetime.now(UTC) - cached.predicted_at).total_seconds()
            if age < self._config.prediction_cache_seconds:
                return cached

        # Registry path
        if self._registry is not None:
            metadata = self._registry.parse_contract(contract_id)
            if metadata is None:
                return None

            model = self._registry.get_model_for_contract(contract_id)
            if model is None:
                return None

            try:
                # Merge strategy context with domain-specific context
                plugin = self._registry.get_plugin(contract_id)
                domain_ctx = plugin.get_prediction_context(metadata) if plugin else {}
                context = {**self._context, **domain_ctx}
                result = model.predict_full(contract_id, metadata, **context)
                result = {**result, "domain": metadata.domain}
                snapshot = result.get("features", result.get("_features"))
                if isinstance(snapshot, dict):
                    result["features"] = dict(snapshot)

                # Phase-1 shadow forecaster (ADR-023 Option B): mirror of
                # DirectionalStrategy._get_prediction's hook — run the domain's
                # shadow_production model on the IDENTICAL context object built
                # above (NEVER re-call get_prediction_context — it mutates EWMA
                # state). Record-only, domain-scoped to the forecaster's own
                # domain. The try/except is pure defense-in-depth: observe() is
                # already fail-soft and never raises.
                if (
                    self._shadow_forecaster is not None
                    and metadata.domain == self._shadow_forecaster.domain
                ):
                    try:
                        if metadata.domain == "crypto":
                            # P1b (ADR-023): WARM the shadow's full-ladder memo
                            # (compute-only) on the IDENTICAL context — recording moved
                            # to LiveTrader's end-of-cycle single-writer pass
                            # (record_event_ladder), so all brackets of an event share
                            # ONE snapshot and the recorded partition telescopes to
                            # Σp≈1. No per-contract row (hence no geometry) is written
                            # here.
                            self._shadow_forecaster.warm(contract_id, metadata, **context)
                        else:
                            # Non-crypto shadow forecaster (out of P1b scope): the
                            # pre-P1b path — observe() records this contract now.
                            # market_price_cents is unavailable at this seam (resolved
                            # later in on_market_data); None lets observe() apply its
                            # own unknown-price placeholder.
                            self._shadow_forecaster.observe(
                                contract_id,
                                metadata,
                                context,
                                market_price_cents=None,
                            )
                    except Exception:
                        logger.debug(
                            "shadow forecaster seam failed for %s", contract_id, exc_info=True
                        )

                prob = float(result.get("probability", 0.5))
                conf = float(result.get("confidence", 0.0))

                # Observe-only feature-starvation tripwire (never blocks); mirror
                # of DirectionalStrategy._get_prediction. Reads, never mutates.
                try:
                    from sibyl.monitoring.feature_starvation import (
                        classify_prediction,
                        get_counter,
                    )

                    _verdict = classify_prediction(result, prob, conf)
                    if _verdict is not None:
                        _groups = plugin.get_feature_groups() if plugin else None
                        get_counter().observe(
                            metadata.domain,
                            contract_id,
                            _verdict,
                            feature_groups=_groups,
                        )
                except Exception:
                    logger.debug(
                        "feature-starvation observe failed for %s",
                        contract_id,
                        exc_info=True,
                    )

                pred = CachedPrediction(
                    cache_key=cache_key,
                    probability=prob,
                    confidence=conf,
                    full_output=result,
                )
                self._prediction_cache[cache_key] = pred
                return pred
            except Exception:
                logger.exception("Prediction failed for %s", contract_id)
                return None

        # Legacy path
        if self._model is not None:
            return self._get_prediction_legacy(contract_id)

        return None

    def _get_prediction_legacy(self, contract_id: str) -> CachedPrediction | None:
        """Legacy prediction path using directly injected model."""
        assert self._model is not None  # Caller checks this
        from sibyl.trading._legacy_parsing import (
            contract_probability,
            parse_contract_id,
        )

        parsed = parse_contract_id(contract_id)
        if parsed is None or not parsed.away_team:
            return None

        week = self._context.get("week")
        if week is None:
            return None

        season = self._context.get("season", parsed.season)

        try:
            result = self._model.predict(
                home_team=parsed.home_team,
                away_team=parsed.away_team,
                season=season,
                week=week,
            )

            prob = contract_probability(parsed, result)
            if prob is None:
                return None

            conf = max(0.1, 1.0 - (result.get("spread_std", 13.5) / 20.0))

            pred = CachedPrediction(
                cache_key=contract_id,
                probability=prob,
                confidence=conf,
                full_output=result,
            )
            self._prediction_cache[contract_id] = pred
            return pred
        except Exception:
            logger.exception("Legacy prediction failed for %s", contract_id)
            return None

    # ------------------------------------------------------------------
    # Directional signal generation
    # ------------------------------------------------------------------

    def _directional_signal(
        self,
        contract_id: str,
        fair_value_cents: float,
        edge_cents: int,
        market_price_cents: int,
        confidence: float,
        prediction: CachedPrediction,
    ) -> list[Signal]:
        """Generate a one-sided directional signal."""
        if not self._check_cooldown(contract_id):
            return []

        model_prob = prediction.probability
        if edge_cents >= self._config.directional_edge_cents:
            side = Side.YES
            price_cents = market_price_cents
            effective_edge = edge_cents
            effective_prob = model_prob
        elif edge_cents <= -self._config.directional_edge_cents:
            side = Side.NO
            price_cents = 100 - market_price_cents
            effective_edge = abs(edge_cents)
            effective_prob = 1.0 - model_prob
        else:
            return []

        # Meta-labeling quality filter
        meta_prob = 1.0
        if self._config.use_meta_labeling and self._meta_classifier is not None:
            meta_prob = self._compute_meta_prob(
                prediction.full_output,
                market_price_cents,
            )
            if meta_prob < self._config.min_meta_prob:
                return []

        # Flip Venn-ABERS intervals for NO side (don't mutate full_output)
        full_out = prediction.full_output
        raw_lo = full_out.get("prob_lower")
        raw_hi = full_out.get("prob_upper")
        if side == Side.NO and raw_lo is not None and raw_hi is not None:
            full_out = {
                **full_out,
                "prob_lower": 1.0 - float(raw_hi),
                "prob_upper": 1.0 - float(raw_lo),
            }

        # Kelly sizing (bounded Kelly with shrinkage)
        quantity = self._compute_quantity(
            effective_prob,
            price_cents,
            meta_prob,
            full_output=full_out,
        )
        if quantity <= 0:
            return []

        signal = Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=price_cents,
            edge_cents=effective_edge,
            model_prob=effective_prob,
            confidence=confidence,
            strategy=self.name,
            meta_prob=meta_prob,
        )

        self._record_signal(contract_id)
        return [signal]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _compute_effective_min_edge(
        self,
        market_price_cents: int,
        domain: str | None = None,
    ) -> int:
        """Compute price-dependent min edge threshold for mode switching.

        Mirrors DirectionalStrategy._compute_effective_min_edge but uses
        ``directional_edge_cents`` as the base instead of ``min_edge_cents``.
        Supports domain-specific bucket overrides.

        Returns adjusted threshold (always >= 1).
        """
        base = self._config.directional_edge_cents
        multiplier = 1.0

        # Resolve bucket table: domain override > default buckets
        buckets = self._config.price_bucket_edges
        if domain and self._config.domain_price_bucket_overrides:
            domain_buckets = self._config.domain_price_bucket_overrides.get(domain)
            if domain_buckets:
                buckets = domain_buckets

        if buckets:
            for bucket, mult in buckets.items():
                lo_s, hi_s = bucket.split("-")
                lo, hi = int(lo_s), int(hi_s)
                if lo <= market_price_cents < hi or (hi == 100 and market_price_cents == 100):
                    multiplier = mult
                    break

        return max(1, round(base * multiplier))

    def _get_market_price(self, market_data: MarketData, orderbook: OrderBook | None) -> int | None:
        if orderbook is not None and orderbook.mid_price_cents is not None:
            return int(orderbook.mid_price_cents)
        if market_data.last_price_cents and 1 <= market_data.last_price_cents <= 99:
            return market_data.last_price_cents
        # Fallback: yes_ask is the cheapest available YES contract.
        # This biases the market price upward vs. true mid, inflating
        # apparent NO-side edge and deflating YES-side edge.  Acceptable
        # as a last resort when no book or last trade is available.
        if market_data.yes_ask_cents and 1 <= market_data.yes_ask_cents <= 99:
            return market_data.yes_ask_cents
        return None

    def _compute_meta_prob(self, full_output: dict[str, Any], market_price_cents: int) -> float:
        if self._meta_classifier is None:
            return 1.0

        try:
            prediction_dict = {
                "predicted_spread": full_output.get("home_spread", 0.0),
                "probability": full_output.get("home_win_probability", 0.5),
                "vegas_spread": 0.0,
                "uncertainty": full_output.get("spread_std", 13.5),
            }
            meta_features = self._meta_classifier.compute_meta_features_from_prediction(
                prediction=prediction_dict,
                game_features=full_output.get("features", {}),
            )
            return float(self._meta_classifier.predict_probability(meta_features))
        except Exception:
            return 1.0

    def _compute_quantity(
        self,
        model_prob: float,
        price_cents: int,
        meta_prob: float,
        full_output: dict[str, Any] | None = None,
    ) -> int:
        """Compute position size using bounded Kelly criterion.

        Uses the same KL-divergence bounded Kelly as DirectionalStrategy,
        with Baker-McHale shrinkage and optional Venn-ABERS integration.
        """
        if price_cents <= 0 or price_cents >= 100:
            return 0

        p = model_prob
        c = price_cents / 100.0

        # Use Bayesian Kelly over Venn-ABERS intervals when available
        prob_lower = full_output.get("prob_lower") if full_output else None
        prob_upper = full_output.get("prob_upper") if full_output else None
        if prob_lower is not None and prob_upper is not None:
            kelly_raw = self._bayesian_kelly(
                float(prob_lower),
                float(prob_upper),
                c,
            )
        else:
            kelly_raw = DirectionalStrategy._bounded_kelly(p, c)

        if kelly_raw <= 0:
            return 0

        # Baker-McHale shrinkage for estimation uncertainty
        edge = abs(p - c)
        n_eff = self._get_n_effective(full_output)
        kelly_raw = DirectionalStrategy._apply_shrinkage(kelly_raw, edge, n_eff)

        if kelly_raw <= 0:
            return 0

        # Regime-dependent Kelly cap (mirrors DirectionalStrategy)
        kelly_cap = self._config.kelly_fraction_cap
        if self._config.regime_kelly_caps is not None and full_output is not None:
            hmm_regime = full_output.get("hmm_regime")
            if hmm_regime is not None and not (
                isinstance(hmm_regime, float) and hmm_regime != hmm_regime
            ):
                regime_int = int(hmm_regime)
                if regime_int in self._config.regime_kelly_caps:
                    kelly_cap = self._config.regime_kelly_caps[regime_int]

        kelly_capped = min(kelly_raw, kelly_cap)

        # Scale by meta-labeling quality
        if self._config.use_meta_labeling and meta_prob < 1.0:
            if meta_prob < 0.4:
                return 0
            elif meta_prob < 0.6:
                kelly_capped *= (meta_prob - 0.4) / 0.2

        bankroll_dollars = self._live_bankroll_cents / 100.0
        quantity = int(kelly_capped * bankroll_dollars / c)

        return min(max(0, quantity), self._config.max_directional_contracts)

    @staticmethod
    def _bayesian_kelly(
        p_lower: float,
        p_upper: float,
        market_prob: float,
        n_points: int = 50,
    ) -> float:
        """Kelly fraction integrated over Venn-ABERS interval.

        Assumes uniform posterior over [p_lower, p_upper].
        Trapezoidal quadrature of bounded Kelly.
        """
        if p_lower >= p_upper:
            return max(0.0, DirectionalStrategy._bounded_kelly(p_lower, market_prob))
        dp = (p_upper - p_lower) / (n_points - 1)
        total = 0.0
        for i in range(n_points):
            p = p_lower + i * dp
            k = max(0.0, DirectionalStrategy._bounded_kelly(p, market_prob))
            weight = 0.5 if (i == 0 or i == n_points - 1) else 1.0
            total += k * weight
        total *= dp
        return total / (p_upper - p_lower)

    def _get_n_effective(self, full_output: dict[str, Any] | None) -> float:
        """Estimate effective sample size from model output."""
        if full_output is None:
            return self._config.default_n_effective
        n = full_output.get("calibration_n")
        if n is not None and n > 0:
            return float(n)
        p_lo = full_output.get("prob_lower")
        p_hi = full_output.get("prob_upper")
        if p_lo is not None and p_hi is not None:
            width = max(float(p_hi) - float(p_lo), 1e-6)
            return 1.0 / (width * width)
        return self._config.default_n_effective
