"""
Multi-strategy signal ensemble with confidence-weighted voting.

Wraps N child strategies, runs them in parallel on each market data event,
and combines signals via majority voting. Only emits a combined signal when
a strict majority of strategies agree on the side for a given contract.

Combination rules:
- Side: strict majority (>50% of strategies that emit a signal)
- Quantity: confidence-weighted average
- Edge: min(edges) -- conservative, only trade if all see edge
- Price: confidence-weighted average
- Confidence: mean(confidences) * agreement_ratio
- Metadata: contributing_strategies, vote_agreement, combination_method

Pipeline:
    MarketData -> [Strategy_1, Strategy_2, ..., Strategy_N]
        -> group by (contract_id, side)
        -> majority vote filter
        -> confidence-weighted combination
        -> list[Signal]
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sibyl.markets.base import MarketData, OrderBook, Position
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class EnsembleConfig:
    """Configuration for signal ensemble."""

    min_agreement: float = 0.5  # Minimum fraction of strategies that must agree (strict majority)
    combination_method: str = "confidence_weighted"  # "confidence_weighted" or "equal_weighted"
    require_unanimous_edge: bool = True  # Only emit if ALL agreeing strategies see edge > 0


#: Keys the ensemble computes itself. Excluded from the child-carry so a child
#: cannot pre-empt or forge them, and so `forecast_prob` keeps flowing through the
#: ADR-021 #24 blend below rather than being carried verbatim.
_ENSEMBLE_OWNED_KEYS = frozenset(
    {
        "contributing_strategies",
        "vote_agreement",
        "combination_method",
        "individual_edges",
        "individual_confidences",
        "forecast_prob",
        "child_metadata_conflicts",
    }
)


#: Keys that identify WHOSE prediction this is. Never carried, under any amount
#: of agreement. `alpha_event_ledger` ties a settlement back to the
#: `(model_id, model_version)` that produced the prediction, and the combined
#: signal is a prediction NO child made -- its `model_prob` is a blend none of
#: them emitted and its `confidence` is scaled by the agreement ratio. Forwarding
#: a child's identity onto it is forgery, and unanimity does not launder it:
#: agreement about whose prediction it WAS does not transfer authorship of the
#: blend. The old drop-everything behaviour was a crude firewall against exactly
#: this -- lossy, but never MIS-attributed -- and carrying by rule would have
#: dismantled it, since a rule that future-proofs the safe direction
#: future-proofs this one identically.
#:
#: Nothing stamps these onto `Signal.metadata` today (`prediction_id` and
#: `feature_set_id` are minted by the ledger AFTER combination), so this is a
#: latent trap, not a live corruption. It is closed anyway: the argument for a
#: rule over a whitelist was that the next key must not depend on someone
#: remembering it.
_NEVER_CARRIED_KEYS = frozenset(
    {
        "prediction_id",
        "feature_set_id",
        "model_id",
        "model_version",
        "model_dir",
        "challenger_name",
        "regime_id",
        "trace_id",
    }
)


def _values_agree(a: Any, b: Any) -> bool:
    """Did two children stamp the same value?

    Deliberately conservative: anything not definitively equal counts as a
    conflict, because the alternative is asserting a group verdict about a value
    we could not actually compare. A numpy array's ``==`` returns an array whose
    truthiness raises, and NaN never equals itself; both land as conflicts.

    Types must match exactly. Python would otherwise report `2 == 2.0` and
    `0 == False` as agreement, and the value CARRIED is child 0's -- so the same
    set of contributors would record an int or a float purely according to
    iteration order, which is order-dependent output in a ledger that is supposed
    to be reproducible.
    """
    if type(a) is not type(b):
        return False
    try:
        return bool(a == b)
    except Exception:
        return False


class SignalEnsembleStrategy(TradingStrategy):
    """Multi-strategy signal ensemble with confidence-weighted voting.

    Wraps N child strategies, runs each on every market data event, and
    combines their signals via majority voting.  Only emits a combined
    signal when a strict majority of strategies agree on the same side
    for a given contract.

    Args:
        strategies: List of child TradingStrategy instances (minimum 2).
        config: Optional EnsembleConfig for tuning combination behavior.

    Raises:
        ValueError: If fewer than 2 strategies are provided.
    """

    def __init__(
        self,
        strategies: list[TradingStrategy],
        config: EnsembleConfig | None = None,
    ) -> None:
        if len(strategies) < 2:
            raise ValueError(
                f"SignalEnsembleStrategy requires at least 2 child strategies, "
                f"got {len(strategies)}"
            )
        # Do not call super().__init__() with a StrategyConfig -- the ensemble
        # does not use cooldown or edge thresholds itself; those belong to the
        # children.
        super().__init__()
        self._strategies = strategies
        self._config = config or EnsembleConfig()

    @property
    def strategies(self) -> list[TradingStrategy]:
        """Child strategies (read-only) — used by WeatherStrategyWrapper to feed side-channels."""
        return self._strategies

    @property
    def name(self) -> str:
        return "signal_ensemble"

    def set_shadow_forecaster(self, forecaster: Any) -> None:
        """Forward the Phase-1 ShadowForecaster (ADR-023) to every child that
        accepts one (hasattr-gated per child — mean-reversion has no prediction
        seam and is skipped).

        Without this forward, ``LiveTrader.set_shadow_forecaster``'s hasattr
        gate saw an ensemble with no hook and skipped SILENTLY — the wrapped
        DirectionalStrategy never received the forecaster and zero shadow rows
        accrued (found by the Phase-1 gmk live verification, 2026-07-04: the
        crypto book runs signal_ensemble, not bare directional).
        """
        forwarded = 0
        for strat in self._strategies:
            if hasattr(strat, "set_shadow_forecaster"):
                # Per-child isolation (panel review #1203, unanimous): one
                # child's failure must not starve its siblings — LiveTrader's
                # outer try/except protects only the ensemble call, not the
                # children behind it.
                try:
                    strat.set_shadow_forecaster(forecaster)
                    forwarded += 1
                except Exception:
                    logger.warning(
                        "signal_ensemble: failed to forward shadow forecaster to %r",
                        getattr(strat, "name", type(strat).__name__),
                        exc_info=True,
                    )
        if forecaster is not None and forwarded == 0:
            logger.warning(
                "signal_ensemble: no child strategy accepts the shadow forecaster — "
                "the shadow seam will not fire on this book"
            )

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Collect signals from all children and combine via majority vote."""
        # 1. Collect signals from all children concurrently (5s timeout per child)
        all_signals: list[Signal] = []
        n_succeeded = 0
        coros = [
            strat.on_market_data(contract_id, market_data, orderbook, positions)
            for strat in self._strategies
        ]
        results = await asyncio.gather(*coros, return_exceptions=True)
        for strat, result in zip(self._strategies, results):
            if isinstance(result, Exception):
                logger.warning(
                    "Child strategy %s raised on %s, skipping: %s",
                    strat.name,
                    contract_id,
                    result,
                )
            elif isinstance(result, list):
                n_succeeded += 1
                all_signals.extend(result)

        if not all_signals:
            return []

        # 2. Group by (contract_id, side)
        groups: dict[tuple[str, str], list[Signal]] = defaultdict(list)
        for sig in all_signals:
            groups[(sig.contract_id, sig.side)].append(sig)

        # 3. For each group, check majority agreement
        #    Denominator is strategies that ran successfully (not errored),
        #    since errored strategies couldn't participate in the vote.
        combined: list[Signal] = []
        n_denominator = n_succeeded if n_succeeded > 0 else len(self._strategies)

        for (cid, side), sigs in groups.items():
            agreement = len(sigs) / n_denominator
            # Uses <= (not <) so that exactly min_agreement is excluded.
            # E.g. min_agreement=0.5 requires >50% agreement (strict majority).
            if agreement <= self._config.min_agreement:
                continue

            # Check unanimous edge if required
            if self._config.require_unanimous_edge:
                if any(s.edge_cents <= 0 for s in sigs):
                    continue

            combined_signal = self._combine_signals(sigs, agreement)
            # Filter zero-edge signals unless it's a position exit
            is_exit = any(s.metadata.get("exit") for s in sigs)
            if combined_signal.edge_cents > 0 or is_exit:
                combined.append(combined_signal)

        return combined

    def _combine_signals(self, signals: list[Signal], agreement_ratio: float) -> Signal:
        """Combine a group of agreeing signals into one combined signal."""
        if self._config.combination_method == "equal_weighted":
            weights = [1.0 / len(signals)] * len(signals)
        else:
            # confidence_weighted
            total_conf = sum(s.confidence for s in signals)
            if total_conf == 0:
                # Fallback to equal weights when all confidences are zero
                weights = [1.0 / len(signals)] * len(signals)
            else:
                weights = [s.confidence / total_conf for s in signals]

        quantity = max(1, round(sum(w * s.quantity for w, s in zip(weights, signals))))
        price = round(sum(w * s.price_cents for w, s in zip(weights, signals)))
        # Clamp price to valid range 1-99
        price = max(1, min(99, price))
        edge = min(s.edge_cents for s in signals)  # conservative
        model_prob = sum(w * s.model_prob for w, s in zip(weights, signals))
        confidence = (sum(s.confidence for s in signals) / len(signals)) * agreement_ratio

        # Child metadata has to survive this rebuild. The method constructs a NEW
        # dict and returns a NEW Signal, so everything a child stamped is dropped
        # unless carried explicitly. That has now cost two keys: ADR-021 #24
        # (`forecast_prob`, hand-copied back below) and weather's `quote_basis`
        # provenance verdict, whose loss re-arms LiveTrader's second-read fallback
        # and lets a synthetic `mid +- half_spread` be recorded as a real venue
        # touch. Carrying a whitelist would just queue up the next casualty, so
        # carry by RULE instead.
        #
        # The rule: a key is a property of the GROUP only when every contributing
        # child stamped it AND all stamped the same value. Present-in-some is not
        # agreement -- the silent children never asserted it. A key the children
        # DISAGREE on is dropped and named in `child_metadata_conflicts`, never
        # resolved to one child's value: picking a winner would invent a group
        # verdict that no member actually holds, which is the exact class of
        # silent wrongness the provenance work exists to remove.
        child_metas = [s.metadata or {} for s in signals]
        shared: set[str] = set(child_metas[0]) if child_metas else set()
        for m in child_metas[1:]:
            shared &= set(m)
        carried: dict[str, Any] = {}
        conflicts: list[str] = []
        for key in sorted(shared - _ENSEMBLE_OWNED_KEYS - _NEVER_CARRIED_KEYS):
            first = child_metas[0][key]
            if all(_values_agree(m[key], first) for m in child_metas[1:]):
                # Deep-copied, not aliased: the child Signal outlives this call
                # (the caller still holds it), so sharing a list or dict would let
                # a later in-place mutation through the combined signal reach back
                # and edit a decision that has already been made.
                #
                # Guarded because `metadata` is typed `Any`: a value that refuses
                # to be copied (an open handle, a lock, a __deepcopy__ that
                # raises) would otherwise propagate out of `_combine_signals`,
                # out of `on_market_data`, and kill the tick for every contract
                # in the batch. A metadata key is decoration on this path; the
                # decision is not. Dropping the key is the safe direction, and it
                # is recorded as a conflict so the loss has a voice rather than
                # being silent -- which is exactly how `forecast_prob` was lost.
                try:
                    carried[key] = copy.deepcopy(first)
                except Exception:  # noqa: BLE001 — a metadata key must never kill a tick
                    logger.warning(
                        "%s: metadata key %r could not be copied — dropped",
                        signals[0].contract_id,
                        key,
                        exc_info=True,
                    )
                    conflicts.append(key)
            else:
                conflicts.append(key)

        metadata: dict[str, Any] = dict(carried)
        if conflicts:
            metadata["child_metadata_conflicts"] = conflicts
            # A dropped key silently reverts to the pre-fix behaviour, so the
            # drop needs a voice. Without this the only trace is a metadata field
            # nothing reads -- which is how the `forecast_prob` loss went
            # unnoticed in the first place.
            logger.warning(
                "%s: child metadata conflict on %s across %s — key(s) dropped",
                signals[0].contract_id,
                ", ".join(conflicts),
                [s.strategy for s in signals],
            )
        # Ensemble-owned keys are written LAST so a child cannot forge the vote
        # record by stamping one of these names.
        metadata.update(
            {
                "contributing_strategies": [s.strategy for s in signals],
                "vote_agreement": agreement_ratio,
                "combination_method": self._config.combination_method,
                "individual_edges": [s.edge_cents for s in signals],
                "individual_confidences": [s.confidence for s in signals],
            }
        )

        # ADR-021 #24 (crypto YES-prob coherence): stamp the calibrated P(YES)
        # FORECAST onto the combined signal, exactly as directional.py does at
        # emit time. The combined ``model_prob`` above is SIDE-RELATIVE (each
        # child's model_prob is the traded-side bet-confidence after the NO-side
        # flip — correct for sizing, wrong for scoring). The measurement ledger
        # (alpha_event_ledger) records ``metadata["forecast_prob"]`` and only
        # falls back to model_prob when it is absent — which is exactly how the
        # crypto book (strategy='signal_ensemble') recorded Brier(p)≈0.73-0.83
        # on side='no' rows where Brier(1-p)≈0.15-0.19. Blend each child's OWN
        # forecast_prob when stamped (directional children stamp it pre-flip);
        # otherwise side-convert the child's model_prob. For a side='no' group
        # this guarantees forecast_prob == 1 - model_prob (the true P(YES)).
        raw_side = signals[0].side
        side_str = str(getattr(raw_side, "value", raw_side)).lower()
        if side_str in ("yes", "no", "side.yes", "side.no"):
            is_no = side_str in ("no", "side.no")
            yes_probs: list[float] = []
            for s in signals:
                child_fp = (s.metadata or {}).get("forecast_prob")
                if isinstance(child_fp, (int, float)) and not isinstance(child_fp, bool):
                    yes_probs.append(float(child_fp))
                elif is_no:
                    yes_probs.append(1.0 - float(s.model_prob))
                else:
                    yes_probs.append(float(s.model_prob))
            metadata["forecast_prob"] = float(sum(w * p for w, p in zip(weights, yes_probs)))

        return Signal(
            contract_id=signals[0].contract_id,
            side=signals[0].side,
            quantity=quantity,
            price_cents=price,
            edge_cents=edge,
            model_prob=model_prob,
            confidence=confidence,
            strategy="signal_ensemble",
            market_id=signals[0].market_id,
            domain=signals[0].domain,
            metadata=metadata,
        )

    async def on_fill(
        self,
        contract_id: str,
        side: str,
        price_cents: int,
        quantity: int,
    ) -> None:
        """Delegate fill notifications to ALL child strategies."""
        for strat in self._strategies:
            try:
                await strat.on_fill(contract_id, side, price_cents, quantity)
            except Exception:
                logger.warning(
                    "Child strategy %s raised on on_fill, skipping",
                    strat.name,
                    exc_info=True,
                )

    async def on_start(self) -> None:
        """Start all child strategies, then mark self as active."""
        for strat in self._strategies:
            await strat.on_start()
        await super().on_start()

    async def on_stop(self) -> None:
        """Stop all child strategies, then mark self as inactive."""
        for strat in self._strategies:
            await strat.on_stop()
        await super().on_stop()

    def update_bankroll(self, equity_cents: int) -> None:
        """Forward bankroll update to all child strategies."""
        for strat in self._strategies:
            strat.update_bankroll(equity_cents)

    async def on_cycle_start(self, positions: list[Position] | None = None) -> None:
        """Delegate cycle start to all child strategies."""
        for strat in self._strategies:
            await strat.on_cycle_start(positions=positions)
