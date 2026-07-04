"""ShadowForecaster — Phase 1 in-process shadow predictor (ADR-023 panel Option B).

Closes the promotion -> order-path transmission gap for a domain's
``shadow_production`` model: it predicts **in-process**, alongside production,
on the *same tick and same context* as the strategy's own prediction, and
records the forecast to the alpha event ledger under the shadow's OWN
identity — record-only, no orders, never blocking production. This is what
lets a ledger-backed paired comparison accrue without a separate shadow
trading service (the ``@shadow`` factory sentinel is deferred indefinitely,
per panel: a category error for what is fundamentally a forecast-skill gate).

Global constraints this class exists to satisfy (see
``docs/superpowers/plans/2026-07-04-phase1-shadow-forecaster.md``):

* **Never blocks, throws into, or delays the production cycle.** Every public
  entry point is fail-soft: any exception is logged and counted, never
  raised.
* **Explicit identity, never inferred.** ``observe()`` mints provenance via
  :func:`sibyl.learning.alpha_event_ledger.mint_signal_provenance` with the
  shadow's OWN ``(model_id, model_version, model_dir)`` — sourced from the
  injected ``ModelEntry``, never from ambient config or a registry lookup
  inside the record path. Recording goes through a DIRECT
  ``ledger.record_prediction`` call — never through
  ``LiveTrader._record_alpha_prediction``, which resolves identity from
  ``tournament_model_id``/``production_model_id`` and would mis-attribute a
  shadow row to production.
* **Separate dedup state.** The forecaster keeps its own ``_seen`` set,
  never shared with ``LiveTrader._forecast_seen`` — sharing would let
  production's record-once for a contract silently suppress the shadow's row
  for the same contract (and vice versa).
* **Ports, not globals.** ``registry_fetch``, ``model_loader``, and ``ledger``
  are all injected so tests never touch PG, disk, or the network, and so
  production wiring (Task 3) can construct real ones without this module
  importing them directly.

Model discovery/reload (``maybe_reload()``) is per-cycle top-of-loop polling,
never a PG LISTEN/NOTIFY channel (a silently-dying connection is worse than a
30-60s discovery lag) — that lands in Task 2.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import structlog

from sibyl.learning.alpha_event_ledger import mint_signal_provenance
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal

if TYPE_CHECKING:
    from sibyl.models.registry import ModelEntry

logger = structlog.get_logger(__name__)

# Paper-book placeholder for an unknown market price (mirrors the "50c-exact
# unknown-price placeholder" convention documented in LiveTraderConfig's
# market-band-filter docstring) — the shadow forecaster records for
# measurement, not trading, so an unknown price still yields a scoreable row.
_UNKNOWN_PRICE_CENTS = 50


class ShadowForecaster:
    """Sidecar that runs a domain's shadow model on production's own context
    and records the forecast to the alpha event ledger under the shadow's
    explicit identity.

    Owned by ``LiveTrader`` (Task 3 wiring), injected into the active
    strategy so ``observe()`` runs immediately after the strategy's own
    ``predict_full`` call, on the IDENTICAL ``context`` dict (never
    re-calling ``get_prediction_context`` — it mutates EWMA state).
    """

    def __init__(
        self,
        ledger: Any,
        registry_fetch: Callable[[], ModelEntry | None],
        model_loader: Callable[[str], Any],
        *,
        domain: str = "crypto",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ledger = ledger
        self._registry_fetch = registry_fetch
        self._model_loader = model_loader
        self.domain = domain
        self._clock = clock

        # Populated by maybe_reload() (Task 2); None means "no shadow
        # registered" — observe() treats that as idle, not an error.
        self._entry: ModelEntry | None = None
        self._model: Any | None = None

        # Own per-process dedup state, contract_id-keyed. Deliberately NOT
        # shared with LiveTrader._forecast_seen (see module docstring).
        self._seen: set[str] = set()

        # Counters (read by logs/portal later — Phase 5).
        self.recorded = 0
        self.errors = 0
        self.cycles_without_shadow = 0
        self.reloads = 0

    def observe(
        self,
        contract_id: str,
        metadata: Any,
        context: dict[str, Any],
        *,
        market_price_cents: int | None,
    ) -> None:
        """Run the shadow model on ``context`` and record one ledger row.

        No-op (not an error) when no shadow model is loaded. Records at most
        once per contract for this forecaster's lifetime (own ``_seen``).
        Never raises — every exception is logged and counted.
        """
        try:
            model = self._model
            entry = self._entry
            if model is None or entry is None:
                return  # idle: no shadow registered for this domain
            if contract_id in self._seen:
                return

            result = model.predict_full(contract_id, metadata, **context)
            forecast_prob = float(result.get("probability", 0.5))
            confidence = float(result.get("confidence", 0.0))

            price_cents = (
                market_price_cents if market_price_cents is not None else _UNKNOWN_PRICE_CENTS
            )
            model_prob_cents = round(forecast_prob * 100)
            edge_cents = model_prob_cents - price_cents
            side = Side.YES if edge_cents >= 0 else Side.NO

            sig = Signal(
                contract_id=contract_id,
                side=side,
                quantity=0,  # record-only: this Signal is never submitted as an order
                price_cents=price_cents,
                edge_cents=edge_cents,
                model_prob=forecast_prob,
                confidence=confidence,
                strategy="shadow_forecaster",
                domain=self.domain,
                metadata={"forecast_prob": forecast_prob},
            )
            mint_signal_provenance(
                sig,
                model_id=entry.model_id,
                model_version=entry.version,
                model_dir=entry.path,
            )
            prediction_id = self._ledger.record_prediction(sig, market_price_cents=price_cents)
            if prediction_id is not None:
                # Mirrors live_trader.py's write-then-mark discipline: a failed
                # write must not be marked seen, or the contract would be
                # orphaned (unobserved) until process restart.
                self._seen.add(contract_id)
                self.recorded += 1
        except Exception:
            logger.warning(
                "shadow_forecaster.observe failed", contract_id=contract_id, exc_info=True
            )
            self.errors += 1
