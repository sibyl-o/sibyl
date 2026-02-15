"""
Edge-based directional trading strategy for prediction markets.

Domain-agnostic: delegates contract parsing and probability estimation to
the DomainRegistry, which routes each contract to the correct domain plugin
(NFL, crypto, etc.). The strategy itself handles only domain-agnostic logic:

    contract_id
    → DomainRegistry.parse_contract()         → ContractMetadata
    → DomainRegistry.get_model_for_contract()  → PredictionModel
    → model.predict_full()                     → {probability, confidence, ...}
    → edge = model_prob - market_price
    → meta-labeling filter (trade quality gate)
    → Kelly sizing (position size)
    → Signal

Signal flow:
    MarketData update
    → Parse contract via registry (identifies domain + type)
    → Check cooldown (no spam)
    → Get model prediction (cached per cache_key with TTL)
    → Calculate edge in cents
    → If |edge| >= threshold:
        → Run meta-labeling quality filter
        → Calculate Kelly-optimal position size
        → Emit Signal for risk layer

Usage:
    from sibyl.trading.directional import DirectionalStrategy, DirectionalConfig
    from sibyl.domains.registry import DomainRegistry

    registry = DomainRegistry()
    registry.register(NFLDomainPlugin(model_dir="models/nfl_v3"))

    strategy = DirectionalStrategy(config=config, registry=registry)
    await strategy.on_start()
    signals = await strategy.on_market_data("KXSB-26-KC", market_data)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.markets.base import MarketData, OrderBook, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)

# Default production model directory (legacy — kept for config compat)
DEFAULT_MODEL_DIR = "models/production/game_outcome_v2"


@dataclass
class DirectionalConfig(StrategyConfig):
    """Configuration specific to directional edge trading.

    Extends base StrategyConfig with edge thresholds and sizing parameters.
    """

    model_dir: str = DEFAULT_MODEL_DIR
    min_edge_cents: int = 5  # Higher than base (3) — directional needs more edge
    max_contracts_per_signal: int = 50  # Conservative for directional
    prediction_cache_seconds: int = 300  # Cache model predictions for 5 min
    use_meta_labeling: bool = True  # Filter trades through meta-label quality gate
    use_kelly_sizing: bool = True  # Size positions with Kelly criterion
    kelly_fraction_cap: float = 0.25  # Max Kelly fraction (quarter-Kelly default)
    bankroll_cents: int = 100_000  # Default bankroll for sizing ($1,000)


@dataclass
class CachedPrediction:
    """Cached prediction from a PredictionModel.

    Stores the full prediction output, reusable across multiple market
    data updates for the same contract key within the TTL window.
    """

    cache_key: str
    probability: float
    confidence: float
    full_output: dict[str, Any]
    predicted_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class DirectionalStrategy(TradingStrategy):
    """Edge-based directional trading strategy.

    Generates buy signals when the model's probability estimate exceeds
    the market price by more than the configured edge threshold, and sell
    signals when the market overprices an outcome.

    Domain-agnostic: uses DomainRegistry to parse contracts and get
    predictions from the appropriate domain model.

    The strategy:
    1. Asks the registry to parse contract_id → ContractMetadata
    2. Gets the domain's model via registry → PredictionModel
    3. Calls model.predict_full() for probability + confidence
    4. Calculates edge = model_prob_cents - market_price_cents
    5. Filters through meta-labeling for trade quality
    6. Sizes positions using Kelly criterion

    Thread-safe: predictions are cached per cache_key with a TTL.
    """

    def __init__(
        self,
        config: DirectionalConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
        # Allow dependency injection for testing (legacy interface)
        model: Any | None = None,
        meta_classifier: Any | None = None,
    ):
        cfg = config or DirectionalConfig()
        super().__init__(cfg)
        self._config: DirectionalConfig = cfg

        # Domain registry for contract routing
        self._registry = registry

        # Legacy: direct model injection (for testing without registry)
        self._model = model
        self._meta_classifier = meta_classifier

        # Prediction cache: cache_key → CachedPrediction
        self._prediction_cache: dict[str, CachedPrediction] = {}

        # Context for models that need it (e.g. NFL week)
        self._context: dict[str, Any] = {}

    @property
    def name(self) -> str:
        return "directional"

    def set_context(self, **kwargs: Any) -> None:
        """Set context for model predictions (e.g., season, week).

        Clears the prediction cache when context changes.
        """
        if kwargs != self._context:
            self._prediction_cache.clear()
            logger.info("Context changed to %s, cleared prediction cache", kwargs)
        self._context = kwargs

    def set_week(self, season: int, week: int) -> None:
        """Set the current season/week for feature extraction.

        Convenience wrapper around set_context() for NFL compatibility.
        """
        self.set_context(season=season, week=week)

    async def on_start(self) -> None:
        """Initialize model components on strategy start."""
        await super().on_start()
        if self._registry is None and self._model is None:
            logger.warning(
                "DirectionalStrategy has no registry or model. "
                "Inject a DomainRegistry or model via the constructor."
            )

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
    ) -> list[Signal]:
        """Generate directional trade signals from market data.

        Returns 0 or 1 signals per market data update. A signal is
        generated only when:
        - Contract ID is recognized by a registered domain
        - Cooldown has elapsed since last signal on this contract
        - Model edge exceeds threshold
        - Meta-labeling approves the trade quality (if enabled)
        """
        # Get prediction via registry or legacy model
        prediction = self._get_prediction(contract_id)
        if prediction is None:
            return []

        # Cooldown check
        if not self._check_cooldown(contract_id):
            return []

        # Get market price (mid-point or last trade)
        market_price_cents = self._get_market_price(market_data, orderbook)
        if market_price_cents is None:
            return []

        # Calculate edge
        model_prob = prediction.probability
        model_prob_cents = round(model_prob * 100)
        edge_cents = model_prob_cents - market_price_cents

        # Determine side and edge magnitude
        if edge_cents >= self._config.min_edge_cents:
            # Model says YES is underpriced -> buy YES
            side = Side.YES
            price_cents = market_price_cents
            effective_edge = edge_cents
        elif edge_cents <= -self._config.min_edge_cents:
            # Model says NO is underpriced -> buy NO
            side = Side.NO
            price_cents = 100 - market_price_cents
            effective_edge = abs(edge_cents)
            model_prob = 1.0 - model_prob
        else:
            return []  # Edge below threshold

        # Meta-labeling quality filter
        meta_prob = 1.0
        if self._config.use_meta_labeling and self._meta_classifier is not None:
            meta_prob = self._compute_meta_prob(
                prediction.full_output, market_price_cents,
            )
            if meta_prob < self._config.min_meta_prob:
                logger.debug(
                    "Meta-label rejected %s: prob=%.2f < %.2f",
                    contract_id, meta_prob, self._config.min_meta_prob,
                )
                return []

        # Kelly sizing
        quantity = self._compute_quantity(
            model_prob=model_prob,
            price_cents=price_cents,
            meta_prob=meta_prob,
        )
        if quantity <= 0:
            return []

        # Build signal
        signal = Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=price_cents,
            edge_cents=effective_edge,
            model_prob=model_prob,
            confidence=prediction.confidence,
            strategy=self.name,
            meta_prob=meta_prob,
        )

        self._record_signal(contract_id)

        logger.info(
            "Signal: %s %s %dx @%d¢ edge=%d¢ model=%.1f%% meta=%.2f",
            side.value.upper(),
            contract_id,
            quantity,
            price_cents,
            effective_edge,
            model_prob * 100,
            meta_prob,
        )

        return [signal]

    # ------------------------------------------------------------------
    # Internal methods
    # ------------------------------------------------------------------

    def _get_prediction(self, contract_id: str) -> CachedPrediction | None:
        """Get or compute a cached prediction for this contract.

        Routes through DomainRegistry if available, falls back to
        legacy direct model injection.
        """
        # Check cache first
        # Use contract_id directly as cache key; the model handles
        # game-level dedup internally (e.g. same game, different contract types
        # may share underlying predictions, but we cache at contract level
        # for simplicity — TTL keeps it fresh)
        cache_key = contract_id
        cached = self._prediction_cache.get(cache_key)
        if cached is not None:
            age = (datetime.now(UTC) - cached.predicted_at).total_seconds()
            if age < self._config.prediction_cache_seconds:
                return cached

        # Try registry path first
        if self._registry is not None:
            metadata = self._registry.parse_contract(contract_id)
            if metadata is None:
                return None  # No domain handles this contract

            model = self._registry.get_model_for_contract(contract_id)
            if model is None:
                return None

            try:
                # Merge strategy context with domain-specific context
                plugin = self._registry.get_plugin(contract_id)
                domain_ctx = plugin.get_prediction_context(metadata) if plugin else {}
                context = {**self._context, **domain_ctx}
                result = model.predict_full(contract_id, metadata, **context)
                prob = float(result.get("probability", 0.5))
                conf = float(result.get("confidence", 0.0))

                pred = CachedPrediction(
                    cache_key=cache_key,
                    probability=prob,
                    confidence=conf,
                    full_output=result,
                )
                self._prediction_cache[cache_key] = pred
                logger.debug(
                    "Predicted %s: prob=%.3f conf=%.2f",
                    contract_id, prob, conf,
                )
                return pred

            except Exception:
                logger.exception("Prediction failed for %s", contract_id)
                return None

        # Legacy path: direct model injection (for testing)
        if self._model is not None:
            return self._get_prediction_legacy(contract_id)

        return None

    def _get_prediction_legacy(self, contract_id: str) -> CachedPrediction | None:
        """Legacy prediction path using directly injected model.

        Supports the old interface where model.predict() returns a dict
        with home_spread, total_points, home_win_probability keys.
        Used only when no registry is configured (testing).
        """
        assert self._model is not None  # Caller checks this

        # Use the old NFL-style parsing for legacy compatibility
        from sibyl.trading._legacy_parsing import parse_contract_id

        parsed = parse_contract_id(contract_id)
        if parsed is None:
            return None

        if not parsed.away_team:
            return None

        season = self._context.get("season", parsed.season)
        week = self._context.get("week")
        if week is None:
            return None

        cache_key = contract_id
        try:
            result = self._model.predict(
                home_team=parsed.home_team,
                away_team=parsed.away_team,
                season=season,
                week=week,
            )

            # Convert legacy dict to probability
            from sibyl.trading._legacy_parsing import contract_probability

            prob = contract_probability(parsed, result)
            if prob is None:
                return None

            conf = max(0.1, 1.0 - (result.get("spread_std", 13.5) / 20.0))

            pred = CachedPrediction(
                cache_key=cache_key,
                probability=prob,
                confidence=conf,
                full_output=result,
            )
            self._prediction_cache[cache_key] = pred
            return pred

        except Exception:
            logger.exception("Legacy prediction failed for %s", contract_id)
            return None

    def _get_market_price(
        self, market_data: MarketData, orderbook: OrderBook | None
    ) -> int | None:
        """Extract the market price in cents for edge calculation.

        Prefers mid-price from the order book (most accurate), falls
        back to last trade price, then to yes_ask.
        """
        if orderbook is not None and orderbook.mid_price_cents is not None:
            return int(orderbook.mid_price_cents)
        if market_data.last_price_cents and 1 <= market_data.last_price_cents <= 99:
            return market_data.last_price_cents
        if market_data.yes_ask_cents and 1 <= market_data.yes_ask_cents <= 99:
            return market_data.yes_ask_cents
        return None

    def _compute_meta_prob(
        self, full_output: dict[str, Any], market_price_cents: int
    ) -> float:
        """Run meta-labeling classifier on this trade opportunity."""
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
            logger.debug("Meta-labeling failed, using default 1.0")
            return 1.0

    def _compute_quantity(
        self,
        model_prob: float,
        price_cents: int,
        meta_prob: float,
    ) -> int:
        """Compute position size using Kelly criterion.

        Kelly fraction = (p * b - q) / b
        where p = model_prob, q = 1-p, b = net payout per dollar risked.

        For binary contracts at price P cents:
            Win: receive 100, pay P -> net profit = 100-P, so b = (100-P)/P
            Lose: pay P -> net loss = P

        Then scale by meta-labeling multiplier and Kelly fraction cap.
        """
        if price_cents <= 0 or price_cents >= 100:
            return 0

        p = model_prob
        cost = price_cents / 100.0
        payout_ratio = (100 - price_cents) / price_cents

        if payout_ratio <= 0:
            return 0

        kelly_raw = (p * payout_ratio - (1 - p)) / payout_ratio

        if kelly_raw <= 0:
            return 0

        kelly_capped = min(kelly_raw, self._config.kelly_fraction_cap)

        # Scale by meta-labeling quality
        if self._config.use_meta_labeling:
            if meta_prob < 0.4:
                meta_mult = 0.0
            elif meta_prob > 0.6:
                meta_mult = 1.0
            else:
                meta_mult = (meta_prob - 0.4) / 0.2
            kelly_capped *= meta_mult

        bankroll_dollars = self._config.bankroll_cents / 100.0
        dollars_to_risk = kelly_capped * bankroll_dollars
        quantity = int(dollars_to_risk / cost)

        quantity = min(quantity, self._config.max_contracts_per_signal)

        return max(0, quantity)
