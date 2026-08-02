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
30-60s discovery lag). Absence of a registered shadow is LOUD — a rate-limited
WARNING plus a monotonically-growing counter — never a silent skip; production
trading is entirely unaffected either way.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from sibyl.learning.alpha_event_ledger import MARKET_PRICE_UNKNOWN_KEY, mint_signal_provenance
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal

if TYPE_CHECKING:
    from sibyl.models.registry import ModelEntry

logger = structlog.get_logger(__name__)

# Paper-book placeholder for an unknown market price (mirrors the "50c-exact
# unknown-price placeholder" convention documented in LiveTraderConfig's
# market-band-filter docstring) — the shadow forecaster records for
# measurement, not trading, so an unknown price still yields a scoreable row.
_UNKNOWN_PRICE_CENTS = 50  # Signal.price_cents is non-optional; never the ledger.

# Minimum gap between "no shadow registered" WARNING log lines. The counter
# (``cycles_without_shadow``) still increments every cycle regardless — only
# the log line is rate-limited, so a dashboard/grep sweep never misses the
# absence, it just isn't paged every 30-60s poll.
_ABSENCE_WARN_INTERVAL_S = 3600.0

# Cooldown before re-attempting a model_loader for the SAME failed
# ``(model_id, version)`` identity. Without this, a persistently-broken
# artifact would retry (and re-warn) every single poll cycle forever — a
# multi-second load attempt on a 30-60s cycle is a real stall, not just log
# spam. A NEW registry identity (a fresh promotion/registration) is never
# subject to this cooldown — it resets the tracked failure immediately.
_FAILED_LOAD_COOLDOWN_S = 1800.0


class QuotePin(Protocol):
    """What ``record_event_ladder`` needs of a caller-supplied quote map.

    Structural, NOT an import of ``live_trader._PinnedQuotes`` — that would be a
    circular import and would couple the shadow to a private class. A Protocol gets
    the type checker to verify the call site anyway.

    `Any` was the first choice here and it was wrong for a specific reason: the
    previous revision's lesson was that adding this parameter silently broke a
    duck-typed collaborator, and `Any` re-arms exactly that. Worse than the
    signature break it would catch is the SILENT one it also catches — a
    collaborator that accepts `quotes` and ignores it re-reads its own book, the
    pin is bypassed, the two identities diverge, and NOTHING raises. A type error
    in CI beats a metric that is quietly wrong for months.
    """

    def get(self, ticker: str) -> tuple[int, int, datetime] | None: ...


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
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic

        # Populated by maybe_reload(); None means "no shadow registered" —
        # observe() treats that as idle, not an error.
        self._entry: ModelEntry | None = None
        self._model: Any | None = None

        # Monotonic timestamp (per ``self._clock``) of the last "no shadow
        # registered" WARNING log line; None until the first absence.
        self._last_absence_warn: float | None = None

        # The last (model_id, version) whose model_loader call FAILED, and
        # when (per ``self._clock``) — None until the first failure. Gates
        # the retry cooldown in maybe_reload(): the SAME failed identity is
        # not re-attempted within _FAILED_LOAD_COOLDOWN_S seconds, but a
        # DIFFERENT new identity is always attempted immediately.
        self._failed_identity: tuple[str, int] | None = None
        self._failed_at: float | None = None

        # Own per-process dedup state, contract_id-keyed. Deliberately NOT
        # shared with LiveTrader._forecast_seen (see module docstring).
        self._seen: set[str] = set()

        # Counters (read by logs/portal later — Phase 5).
        self.recorded = 0
        self.errors = 0
        self.cycles_without_shadow = 0
        self.reloads = 0

    def maybe_reload(self) -> None:
        """Poll ``registry_fetch`` for this domain's ``shadow_production``
        entry and reload the model on an identity change.

        Called by ``LiveTrader`` at top-of-cycle (never mid-contract-loop —
        a model load is a multi-second operation, acceptable only at the
        30-60s poll boundary). Never raises — same fail-soft contract as
        ``observe()``.

        Branches:

        * ``registry_fetch`` raises -> WARNING + ``errors += 1``, current
          state (model/entry) is left untouched.
        * No shadow registered (``None``) -> drop any currently-loaded model
          (a demotion must stop recording under a stale identity),
          increment ``cycles_without_shadow``, and log a WARNING at most
          once per ``_ABSENCE_WARN_INTERVAL_S`` seconds.
        * Entry present with the SAME ``(model_id, version)`` already
          loaded -> no-op; ``model_loader`` is not called.
        * Entry present with a NEW identity that is ALSO the last identity
          whose load FAILED, within ``_FAILED_LOAD_COOLDOWN_S`` seconds of
          that failure -> ``model_loader`` is NOT re-attempted (a
          multi-second load retried every 30-60s poll against a
          persistently-broken artifact is a real stall, not just log
          noise); treated as absence — ``cycles_without_shadow`` increments
          and the same rate-limited absence WARNING covers it. A
          DIFFERENT new identity is always attempted immediately,
          regardless of an in-progress cooldown for some other identity.
        * Entry present with a NEW identity (first attempt, or past
          cooldown) -> ``model_loader`` runs. On failure: DROP the model
          and entry (``self._model = None; self._entry = None`` — a shadow
          row must never keep recording under a stale identity, e.g. one a
          promotion has since handed to production), WARNING +
          ``errors += 1``, and remember the failed identity + failure time
          to start the cooldown. On success: swap in the new model/entry,
          increment ``reloads``, log INFO with the old->new identity, clear
          ``_seen`` (a new identity is a new natural key — re-recording
          contracts already seen under the old identity is correct, not a
          duplicate), and clear any tracked failed-identity cooldown.

        The whole body runs under ONE outer try/except (parity with
        ``observe()``'s fail-soft pattern) in addition to the two inner,
        specifically-messaged try/excepts around ``registry_fetch``/
        ``model_loader`` above — the outer wrap is a safety net for anything
        NOT already covered by those two (e.g. a bad ``clock`` callable, or a
        logging call itself raising), so truly nothing in this method can
        ever escape to the caller.
        """
        try:
            try:
                entry = self._registry_fetch()
            except Exception:
                logger.warning(
                    "shadow_forecaster.maybe_reload registry_fetch failed", exc_info=True
                )
                self.errors += 1
                return

            if entry is None:
                self._entry = None
                self._model = None
                self._note_absence("no shadow_production model")
                return

            old_entry = self._entry
            old_identity = (
                (old_entry.model_id, old_entry.version) if old_entry is not None else None
            )
            new_identity = (entry.model_id, entry.version)
            if old_identity == new_identity:
                return  # unchanged identity: no-op, loader not called

            if self._failed_identity == new_identity and self._failed_at is not None:
                now = self._clock()
                if (now - self._failed_at) < _FAILED_LOAD_COOLDOWN_S:
                    # Same identity that already failed to load, still within
                    # cooldown: skip the retry entirely (never mind re-warn) —
                    # a bad artifact must not be retried every single poll
                    # cycle. Model/entry are already dropped from the prior
                    # failure; treat this cycle as an absence.
                    self._note_absence(
                        f"shadow_production model failed to load and is in cooldown "
                        f"(identity={new_identity}, retry in "
                        f"{_FAILED_LOAD_COOLDOWN_S - (now - self._failed_at):.0f}s)"
                    )
                    return
                # Cooldown expired: fall through and retry the load below.

            try:
                model = self._model_loader(entry.path)
            except Exception:
                # DROP the model + entry — never keep recording under a stale
                # identity (e.g. one a promotion has since handed to
                # production). One missed cycle is safer than mis-attribution.
                self._model = None
                self._entry = None
                self.errors += 1
                self._failed_identity = new_identity
                self._failed_at = self._clock()
                logger.warning(
                    "shadow_forecaster.maybe_reload model_loader failed; dropping shadow "
                    "identity (no recording until a working artifact loads)",
                    domain=self.domain,
                    old_identity=old_identity,
                    attempted_identity=new_identity,
                    cooldown_s=_FAILED_LOAD_COOLDOWN_S,
                    exc_info=True,
                )
                return

            self._model = model
            self._entry = entry
            self.reloads += 1
            self._seen.clear()
            self._failed_identity = None
            self._failed_at = None
            logger.info(
                "shadow_forecaster reloaded",
                domain=self.domain,
                old_identity=old_identity,
                new_identity=new_identity,
            )
        except Exception:
            logger.warning("shadow_forecaster.maybe_reload failed unexpectedly", exc_info=True)
            self.errors += 1

    def _note_absence(self, reason: str) -> None:
        """Shared "no shadow available this cycle" bookkeeping.

        Used both for a genuinely unregistered shadow AND for a registered
        identity whose load is being skipped under the failed-load cooldown
        — from the paired-gate's perspective both are "no shadow data this
        cycle", and both get the same rate-limited WARNING treatment so a
        persistently-broken artifact doesn't page every poll cycle.
        """
        self.cycles_without_shadow += 1
        now = self._clock()
        if (
            self._last_absence_warn is None
            or (now - self._last_absence_warn) >= _ABSENCE_WARN_INTERVAL_S
        ):
            logger.warning(
                f"shadow forecaster: {reason} for {self.domain} — paired-gate data NOT "
                f"accruing (cycle {self.cycles_without_shadow})",
                domain=self.domain,
                cycles_without_shadow=self.cycles_without_shadow,
            )
            self._last_absence_warn = now

    def observe(
        self,
        contract_id: str,
        metadata: Any,
        context: dict[str, Any],
        *,
        market_price_cents: int | None,
        event_ticker: str | None = None,
        strike_type: str | None = None,
        floor_strike: float | None = None,
        cap_strike: float | None = None,
        horizon_bucket: str | None = None,
    ) -> None:
        """Run the shadow model on ``context`` and record one ledger row.

        No-op (not an error) when no shadow model is loaded. Records at most
        once per contract for this forecaster's lifetime (own ``_seen``).
        Never raises — every exception is logged and counted.

        The ``event_ticker``/``strike_type``/``floor_strike``/``cap_strike``/
        ``horizon_bucket`` kwargs are the crypto scalar-bracket geometry (Step 0,
        the hard prerequisite for this task): forwarded VERBATIM to
        ``record_prediction``. A shadow row with a NULL ``floor_strike`` isn't
        dropped, it's silently mis-scored — the RPS scoreboard's bracket sort
        (``scoreboard.py::_bracket_sort_key``) defaults a missing floor to
        ``-inf``, degrading the partition order to arbitrary instead of raising.
        The caller (the seam in ``directional.py``/``hybrid.py``) is responsible
        for deriving these EXACTLY as production does, via
        ``sibyl.execution.crypto_bracket_fields`` — this method only forwards
        whatever it is given, all optional/``None``-default so non-bracket
        domains (out of Phase-1 scope) are unaffected.

        ``context`` is the IDENTICAL dict/values production's own
        ``predict_full`` just used (never re-derived here) — ``predict_full``
        must not mutate context VALUES in-place (verified: crypto's
        ``CryptoFeatureExtractor.extract`` filters+``.copy()``s the ``prices``
        DataFrame before touching it, never writing back into the caller's
        object; see ``test_observe_does_not_mutate_context``), or production's
        cached objects (e.g. the ``prices`` DataFrame) would leak state
        across the two calls sharing one context.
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
            # Declare the coercion. Without this the ledger's convenience fallback
            # launders the sentinel straight back into the measurement column.
            quote_unknown = market_price_cents is None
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
                metadata={
                    "forecast_prob": forecast_prob,
                    **({MARKET_PRICE_UNKNOWN_KEY: True} if quote_unknown else {}),
                },
            )
            mint_signal_provenance(
                sig,
                model_id=entry.model_id,
                model_version=entry.version,
                model_dir=entry.path,
            )
            prediction_id = self._ledger.record_prediction(
                sig,
                # The ORIGINAL, not the coerced `price_cents`. `Signal.price_cents`
                # is a non-optional int so `edge_cents` needs the 50 sentinel — but
                # the ledger column is the MEASUREMENT, and there "unknown" must stay
                # NULL. Writing the sentinel here destroys, one line after receiving
                # it, the fact that no quote existed.
                market_price_cents=market_price_cents,
                event_ticker=event_ticker,
                strike_type=strike_type,
                floor_strike=floor_strike,
                cap_strike=cap_strike,
                horizon_bucket=horizon_bucket,
            )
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

    def warm(self, contract_id: str, metadata: Any, **context: Any) -> None:
        """Run the shadow model on ``context`` to refresh its full-ladder memo,
        recording NOTHING.

        This is the COMPUTE half of ``observe()`` (P1b, ADR-023) — it calls
        ``model.predict_full`` exactly as ``observe()`` does, which for crypto
        populates ``CryptoPredictionModel._ladder_cache`` as a side effect, so
        a later ``record_event_ladder(event_ticker)`` call has a fresh
        partition to read via ``latest_partition``. It writes no ledger row
        and never touches ``self._seen`` — that dedup set exists purely to
        gate actual recording (``observe()`` / ``record_event_ladder()``), so
        ``warm()`` deliberately does not consult it: the whole point is to
        keep the memo fresh at THIS cycle's context every time it is called,
        not to compute once and skip thereafter.

        No-op (not an error) when no shadow model is loaded. Never raises —
        same fail-soft contract as ``observe()``.
        """
        try:
            model = self._model
            entry = self._entry
            if model is None or entry is None:
                return  # idle: no shadow registered for this domain
            model.predict_full(contract_id, metadata, **context)
        except Exception:
            logger.warning("shadow_forecaster.warm failed", contract_id=contract_id, exc_info=True)
            self.errors += 1

    def record_event_ladder(
        self,
        event_ticker: str,
        snapshot: datetime | None = None,
        quotes: QuotePin | None = None,
    ) -> int:
        """Record one ``record_only=True`` ledger row per bracket of
        ``event_ticker``'s freshest cached partition.

        Reads ``model.latest_partition(event_ticker)`` (Task 5 shape:
        ``{ticker: p_yes}`` for every leg of the event, or ``None`` on a cold
        memo — nothing scored this cycle). A cold memo means "record
        nothing, never force-compute" (this method has no ``context`` to
        predict from even if it wanted to; ``warm()``, or a strategy's own
        ``predict_full`` call for crypto, is what warms the memo).

        ``snapshot`` (P1b hardening): the single decision-time timestamp stamped
        as ``created_at`` on EVERY synthesized bracket signal. The caller
        (``LiveTrader._record_crypto_full_ladders``) passes the SAME snapshot it
        used for the production identity's rows, so all rows of BOTH identities'
        partitions share ONE ``predicted_at`` — the paired comparator's ``since``
        predicate can never bisect a partition, and the single-snapshot invariant
        is literally true across identities. Default ``None`` -> ``now()``
        computed ONCE at method entry, so even the standalone path is
        single-snapshot per event, never per-bracket.

        Geometry for each bracket ticker is resolved EXACTLY the way the
        directional.py/hybrid.py seam resolves it for a single contract in
        ``observe()`` — a lightweight ``SimpleNamespace(contract_id=ticker,
        created_at=...)`` fed to ``crypto_scalar_bracket_fields``/
        ``crypto_horizon_bucket`` (which transparently consult the
        scanned-market cache for authoritative floor/cap/strike_type) — so
        every shadow row carries the SAME geometry semantics as a production
        row for the same ticker.

        ``market_price_cents`` is resolved from that SAME cache, per bracket, by
        the SAME ``scanned_quote_cents``/``traded_side_quote`` pair the production
        ladder uses. An earlier revision of this docstring claimed a quote "has no
        per-bracket analogue at this seam"; that was true only while the
        production path had no analogue either. Once production started stamping
        a real quote, leaving this path on NULL silently broke the comparison this
        forecaster exists for: ``scoreboard._market_rps_for_event`` returns
        ``None`` if ANY bracket of an event has a NULL price, so the shadow
        identity's ``rps_skill`` would have been ``None`` for every event forever
        — edge-vs-market computable for exactly ONE of the two identities being
        compared, which is the ADR-027 objective silently half-dead. When the
        cache has no usable quote the row still records ``None``, never a
        placeholder: an unpriced row is dropped from the market baseline, whereas
        a fabricated one poisons it.

        Own ``_seen`` dedup, shared with ``observe()``: a bracket ticker
        already recorded by either method is skipped. Fail-soft per bracket:
        a single bracket that fails to record is logged, counted, and
        skipped — the OTHER brackets in the same event still get recorded
        (never fabricate the failed one's fields; a resulting incomplete
        partition is caught downstream by the Sigma-p firewall, not silently
        patched here). The whole body is additionally wrapped so a totally
        unexpected failure (e.g. a broken ``model``) can never raise.

        Returns the count of rows actually recorded (0 on a cold memo, no
        shadow loaded, or total failure).
        """
        try:
            # ONE snapshot for the whole ladder, resolved at method entry — never
            # per-bracket (a per-bracket now() would split one partition's
            # predicted_at across rows).
            snap = snapshot if snapshot is not None else datetime.now(UTC)

            model = self._model
            entry = self._entry
            if model is None or entry is None:
                return 0  # idle: no shadow registered for this domain

            probs = model.latest_partition(event_ticker)
            if not probs:
                return 0  # cold memo (or empty ladder): nothing to record

            from sibyl.execution.crypto_bracket_fields import (
                crypto_horizon_bucket,
                crypto_scalar_bracket_fields,
                scanned_quote_cents,
                traded_side_quote,
            )

            recorded_count = 0
            for ticker, p_yes in probs.items():
                if ticker in self._seen:
                    continue
                try:
                    forecast_prob = float(p_yes)
                    geom = SimpleNamespace(contract_id=ticker, created_at=snap)
                    (
                        leg_event_ticker,
                        strike_type,
                        floor_strike,
                        cap_strike,
                    ) = crypto_scalar_bracket_fields(geom)
                    horizon_bucket = crypto_horizon_bucket(geom)

                    model_prob_cents = round(forecast_prob * 100)
                    # The caller pins one quote map per event so production and
                    # this shadow cannot observe different books for the same event
                    # (`live_trader._PinnedQuotes`). Standalone callers pass none and
                    # read the cache directly, which is the pre-pin behaviour.
                    quote = (
                        quotes.get(ticker) if quotes is not None else scanned_quote_cents(ticker)
                    )
                    if quote is None:
                        # Unknown stays unknown. The side is still recorded so the
                        # row is a complete forecast, but it is chosen against the
                        # placeholder, which is the only reference available.
                        market_price_cents = None
                        quote_bid_cents = quote_ask_cents = None
                        quote_observed_at = None
                        edge_cents = model_prob_cents - _UNKNOWN_PRICE_CENTS
                        side = Side.YES if edge_cents >= 0 else Side.NO
                        price_cents = _UNKNOWN_PRICE_CENTS
                    else:
                        bid, ask, quote_observed_at = quote
                        side, price_cents, edge_cents = traded_side_quote(
                            model_prob_cents, bid, ask
                        )
                        market_price_cents = price_cents
                        # The RAW touch, not side-relative: what makes a market
                        # baseline independent of the side this model chose.
                        quote_bid_cents, quote_ask_cents = bid, ask

                    metadata: dict[str, Any] = {"forecast_prob": forecast_prob}
                    if market_price_cents is None:
                        # Declare the absence so the ledger does not fall back to
                        # the coerced sentinel.
                        metadata[MARKET_PRICE_UNKNOWN_KEY] = True

                    sig = Signal(
                        contract_id=ticker,
                        side=side,
                        quantity=0,  # record-only: never submitted as an order
                        price_cents=price_cents,
                        edge_cents=edge_cents,
                        model_prob=forecast_prob,
                        confidence=0.0,
                        strategy="shadow_forecaster",
                        domain=self.domain,
                        metadata=metadata,
                        created_at=snap,  # ONE predicted_at across the whole ladder
                    )
                    mint_signal_provenance(
                        sig,
                        model_id=entry.model_id,
                        model_version=entry.version,
                        model_dir=entry.path,
                    )
                    prediction_id = self._ledger.record_prediction(
                        sig,
                        # A real traded-side touch when the scan cache has one;
                        # NULL when it does not — never the sentinel.
                        market_price_cents=market_price_cents,
                        quote_bid_cents=quote_bid_cents,
                        quote_ask_cents=quote_ask_cents,
                        quote_observed_at=quote_observed_at,
                        event_ticker=leg_event_ticker,
                        strike_type=strike_type,
                        floor_strike=floor_strike,
                        cap_strike=cap_strike,
                        horizon_bucket=horizon_bucket,
                        record_only=True,
                    )
                    if prediction_id is not None:
                        # Same write-then-mark discipline as observe(): a
                        # failed write must not be marked seen, so it is
                        # retried next cycle instead of orphaned.
                        self._seen.add(ticker)
                        self.recorded += 1
                        recorded_count += 1
                except Exception:
                    logger.warning(
                        "shadow_forecaster.record_event_ladder bracket failed",
                        event_ticker=event_ticker,
                        contract_id=ticker,
                        exc_info=True,
                    )
                    self.errors += 1
            return recorded_count
        except Exception:
            logger.warning(
                "shadow_forecaster.record_event_ladder failed",
                event_ticker=event_ticker,
                exc_info=True,
            )
            self.errors += 1
            return 0
