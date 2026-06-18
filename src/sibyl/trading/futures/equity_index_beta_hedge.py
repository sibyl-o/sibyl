"""Equity-index futures overlay for beta hedging the Festina equity book.

The Festina v7 production strategy holds a long-only basket of US equities
selected by conviction composite. That book has unhedged equity-beta
exposure — when the SPX drops 1%, the book drops roughly its weighted-
average beta times 1%. For an operator who wants to lock in alpha while
removing market risk, the cleanest hedge is a small short position in a
liquid equity-index future (MES preferred at retail size, $5/index-point
multiplier — fits a sub-$200k account cleanly without overhedging).

Strategy:
  1. Compute the dollar-beta of the existing equity book:
       dollar_beta = Σ (position_value × per_ticker_beta)
  2. Compute the dollar exposure per MES (= price_cents × multiplier_cents)
     and per ES (multiplier 50 vs 5).
  3. Target hedge contracts = -dollar_beta / dollar_exposure_per_contract.
     The negative sign makes a long equity book hedged with a SHORT futures
     position. Round to nearest integer; clamp by config.max_hedge_contracts.
  4. Emit a Signal for the delta between current hedge position and target.

The beta source is a pluggable callable (BetaFetcher) — production injects
a fetcher that reads computed factor exposures from the equities feature
store; tests inject a small dict.

This is a *pure overlay*: it never opens a long-only equity index position
(would amplify the book's beta, not hedge it). The strategy refuses to
emit a long signal regardless of market direction. If the equity book
flips to net short (impossible for a long-only Festina, but defensive code
for future operator changes), the strategy goes flat rather than long.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from sibyl.ipc.book_state import BookState
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.markets.futures_registry import FuturesContractRegistry
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


# Caller-injected: returns the per-ticker beta vs the chosen index, or None
# if the ticker is not in the beta universe (default 1.0 is then applied).
BetaFetcher = Callable[[str], float | None]


@dataclass
class EquityIndexBetaHedgeConfig(StrategyConfig):
    """Configuration for the beta-hedge overlay.

    Defaults preserve a "small overlay, low impact" profile. Operators
    sized larger than $1M should bump max_hedge_contracts; sub-$50k
    operators may want to disable the strategy entirely (the smallest
    MES position is already $26k notional at typical 2026 index levels).
    """

    hedge_root: str = "MES"  # MES preferred over ES for retail; smaller increments
    max_hedge_contracts: int = 5  # Hard cap on hedge size
    default_beta: float = 1.0  # When BetaFetcher returns None
    rebalance_threshold_contracts: int = 1  # Don't churn for sub-1-contract drift
    enabled: bool = True
    # Audit 2026-05-25 §3f follow-up: directory for the
    # equity_index_beta_hedge.json snapshot the /api/portal/futures
    # widget reads. Default is None ("don't write a snapshot unless a
    # real producer explicitly opts in"). The previous default of "data"
    # — a process-cwd-relative path — meant every unit test that built
    # this config without overriding state_dir wrote a snapshot into the
    # repo's data/ dir; one such artifact got committed (#679) and shipped
    # a fake "+$500M dollar beta" to the live dashboard. No production
    # caller wires this strategy today, so None keeps the panel honestly
    # "writer not wired" until one does (and sets an explicit absolute dir).
    state_dir: str | None = None

    # ── Learned-policy modulation (ADR-012, gated) ──────────────────────
    # When ``policy_path`` is set AND the file exists (i.e. the deploy gate has
    # promoted ES weights into the production path), the deep-hedger policy
    # modulates *how far* to rebalance toward the analytical dollar-beta target
    # each cycle — a cost-aware rebalance band rather than a hard threshold. The
    # policy can only move the hedge *between* the current position and the
    # analytical target (never overhedge, never flip sign), so an absent or
    # ungated path leaves behavior byte-identical to the analytical overlay.
    policy_path: str | None = None
    normalizer_path: str | None = None
    assumed_iv: float = 0.18  # ATM IV feature proxy for the index (annualized)

    # ── Kernel-resident inference (ADR-007 A2, gated) ───────────────────
    # When True AND the warm sibyl-dx kernel is reachable, the policy forward
    # pass runs through the OCaml ``Deep_hedger`` NN via ``get_kernel()`` — the
    # canonical engine — instead of the NumPy twin. The two are parity-identical
    # (the twin is byte-for-byte the same math, enforced by
    # ``test_nn_ocaml_parity``), so this changes *where* the forward runs, never
    # the result. Falls back to the twin on ANY kernel error, and is a no-op
    # until an operator opts in, so default behaviour is byte-identical.
    use_kernel_inference: bool = False


class EquityIndexBetaHedge(TradingStrategy):
    """Pure beta-overlay strategy.

    Generates one signal per cycle: the SHORT-side adjustment to the
    futures hedge so the net portfolio beta lands near zero. The strategy
    does not emit long signals — a long equity index hedge against a long
    equity book is the opposite of a hedge.
    """

    def __init__(
        self,
        config: EquityIndexBetaHedgeConfig | None = None,
        registry: FuturesContractRegistry | None = None,
        beta_fetcher: BetaFetcher | None = None,
    ) -> None:
        super().__init__(config or EquityIndexBetaHedgeConfig())
        self._cfg: EquityIndexBetaHedgeConfig = self.config  # type: ignore[assignment]
        self._registry = registry or FuturesContractRegistry()
        self._beta_fetcher = beta_fetcher
        # Lazily-loaded learned policy (None until first use; False = load failed).
        self._policy: object | None = None
        self._normalizer: object | None = None
        self._policy_loaded = False
        # Raw weights blob ({"layers": [...]}) for the OCaml kernel path — the
        # nn_forward "net" payload. None unless a policy is loaded.
        self._policy_weights: dict[str, object] | None = None

    @property
    def name(self) -> str:
        return "equity_index_beta_hedge"

    # ------------------------------------------------------------------
    # ABC hooks
    # ------------------------------------------------------------------

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """No-op — beta hedge is cycle-driven, not tick-driven."""
        return []

    async def on_cycle_start(self, positions: list[Position] | None = None) -> None:
        return None

    # ------------------------------------------------------------------
    # Signal generation
    # ------------------------------------------------------------------

    def generate_hedge_signal(
        self,
        equity_positions: list[Position],
        current_hedge_quantity: int = 0,
        latest_index_price_cents: int | None = None,
    ) -> Signal | None:
        """Compute the SHORT-side hedge adjustment for the equity book.

        Args:
            equity_positions: Long-only equity positions from Festina (or
                the broader equity book). Non-equity positions in the list
                are silently ignored.
            current_hedge_quantity: Signed contract count of the existing
                hedge. Positive = long hedge (operator override; the
                strategy will reduce toward 0), negative = short hedge.
            latest_index_price_cents: Last index price (e.g. SPX or
                front-month ES settle) in cents. Used to compute dollar
                exposure per contract. None → strategy returns None.

        Returns:
            A SELL Signal sized to bring the net portfolio beta toward 0,
            or None when the book is already neutral or the inputs are
            insufficient.
        """
        if not self._cfg.enabled:
            return None
        if latest_index_price_cents is None or latest_index_price_cents <= 0:
            return None

        dollar_beta = self._compute_book_dollar_beta(equity_positions)
        if dollar_beta <= 0:
            # No long-equity exposure to hedge — also catches the
            # short-book case (defensive).
            return self._maybe_flatten(current_hedge_quantity, latest_index_price_cents)

        try:
            family = self._registry.family(self._cfg.hedge_root)
        except KeyError:
            logger.warning(
                "Beta hedge: unknown hedge root %s — strategy disabled",
                self._cfg.hedge_root,
            )
            return None

        dollar_per_contract = latest_index_price_cents * family.multiplier_cents
        if dollar_per_contract <= 0:
            return None

        # Negative target: short hedge. Round to nearest contract.
        raw_target = -dollar_beta / dollar_per_contract
        analytical_target = self._clamp_target(raw_target)

        # Learned-policy modulation (ADR-012). Falls back to the analytical
        # target when no gated policy is present.
        target_quantity = self._policy_modulated_target(
            analytical_target=analytical_target,
            current_hedge_quantity=current_hedge_quantity,
        )
        delta = target_quantity - current_hedge_quantity

        # Audit 2026-05-25 §3f follow-up: persist the snapshot for the
        # /api/portal/futures dashboard widget. Write BEFORE the
        # rebalance-threshold short-circuit so the operator sees the
        # latest target even on cycles that don't emit a signal.
        try:
            front = self._registry.front_month(self._cfg.hedge_root, as_of=datetime.now(UTC).date())
            self._write_state_snapshot(
                hedge_root=self._cfg.hedge_root,
                front_month=front.contract_month,
                dollar_beta_cents=int(dollar_beta),
                target_hedge_quantity=int(target_quantity),
                current_hedge_quantity=int(current_hedge_quantity),
                delta=int(delta),
            )
        except Exception as exc:  # noqa: BLE001 — observability never blocks trading
            logger.debug("beta-hedge state snapshot skipped: %s", exc)

        if abs(delta) < self._cfg.rebalance_threshold_contracts:
            return None

        return self._build_signal(
            target_quantity=target_quantity,
            delta=delta,
            family=family,
            latest_index_price_cents=latest_index_price_cents,
            dollar_beta=dollar_beta,
            analytical_target=analytical_target,
        )

    def _write_state_snapshot(
        self,
        *,
        hedge_root: str,
        front_month: str,
        dollar_beta_cents: int,
        target_hedge_quantity: int,
        current_hedge_quantity: int,
        delta: int,
    ) -> None:
        """Persist the latest hedge-target snapshot to
        ``data/equity_index_beta_hedge.json`` so the /api/portal/futures
        widget can render `EquityIndexBetaHedge` live values instead of
        the "writer not wired" placeholder.

        Atomic write via tempfile + os.replace — never leaves a torn
        write visible to a concurrent dashboard read. Failures are
        swallowed (logged at debug) so live trading is never blocked
        by a stale FS / disk-full / etc.

        No-op when ``state_dir`` is None (the default): the snapshot only
        lands when a real producer explicitly configures a directory, so
        tests and un-wired runs never pollute the repo's data/ dir.
        """
        if self._cfg.state_dir is None:
            return
        try:
            payload = {
                "computed_at": datetime.now(UTC).isoformat(),
                "hedge_root": hedge_root,
                "front_month": front_month,
                "dollar_beta_cents": dollar_beta_cents,
                "target_hedge_quantity": target_hedge_quantity,
                "current_hedge_quantity": current_hedge_quantity,
                "delta": delta,
            }
            path = Path(self._cfg.state_dir) / "equity_index_beta_hedge.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, sort_keys=True))
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("beta-hedge atomic write failed: %s", exc)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _compute_book_dollar_beta(self, positions: list[Position]) -> int:
        """Sum dollar-beta exposure across the equity book.

        Equity positions have multiplier=1 (Phase 0 hotfix invariant).
        position_value_cents = avg_entry_cents × quantity. Per-ticker beta
        from the BetaFetcher; default 1.0 when the ticker is unknown.
        Returns the result in cents to keep arithmetic integer-only.
        """
        dollar_beta_cents = 0.0
        for pos in positions:
            # Skip non-equity (futures, options, etc.) — equity positions
            # have multiplier=1 by construction. Anything else is either
            # already in our hedge sleeve or a different domain.
            if pos.multiplier != 1:
                continue
            if pos.side not in (Side.BUY, Side.YES):
                continue  # Defensive: long-only equity book invariant
            beta = self._lookup_beta(pos.contract_id)
            position_value = pos.avg_entry_cents * pos.quantity
            dollar_beta_cents += position_value * beta
        return int(dollar_beta_cents)

    def _lookup_beta(self, ticker: str) -> float:
        if self._beta_fetcher is None:
            return self._cfg.default_beta
        beta = self._beta_fetcher(ticker)
        if beta is None:
            return self._cfg.default_beta
        return beta

    def _clamp_target(self, raw_target: float) -> int:
        """Round to nearest integer and clamp by max_hedge_contracts.

        The clamp is symmetric: negative targets (short hedges) clip at
        -max_hedge_contracts; positive targets clip at 0 (the strategy
        does not emit long hedges).
        """
        rounded = int(round(raw_target))
        # Long hedges are not part of the strategy — clip at 0
        if rounded > 0:
            return 0
        return max(rounded, -self._cfg.max_hedge_contracts)

    def _maybe_flatten(
        self,
        current_hedge_quantity: int,
        latest_index_price_cents: int,
    ) -> Signal | None:
        """When the equity book has no positive beta, unwind any existing
        short hedge by emitting a BUY signal sized to flatten."""
        if current_hedge_quantity == 0:
            return None
        if current_hedge_quantity > 0:
            # Long hedge — sell to flatten. Strategy never opens longs but
            # operators may have inherited one; honor the unwind.
            try:
                family = self._registry.family(self._cfg.hedge_root)
            except KeyError:
                return None
            return self._build_signal(
                target_quantity=0,
                delta=-current_hedge_quantity,
                family=family,
                latest_index_price_cents=latest_index_price_cents,
                dollar_beta=0,
            )
        # Short hedge — buy to flatten
        try:
            family = self._registry.family(self._cfg.hedge_root)
        except KeyError:
            return None
        return self._build_signal(
            target_quantity=0,
            delta=-current_hedge_quantity,
            family=family,
            latest_index_price_cents=latest_index_price_cents,
            dollar_beta=0,
        )

    def _build_signal(
        self,
        target_quantity: int,
        delta: int,
        family,  # FuturesFamilySpec
        latest_index_price_cents: int,
        dollar_beta: int,
        analytical_target: int | None = None,
    ) -> Signal:
        """Convert a delta into a Signal on the family's front-month."""
        front = self._registry.front_month(self._cfg.hedge_root, as_of=datetime.now(UTC).date())
        side = Side.BUY if delta > 0 else Side.SELL
        metadata: dict[str, object] = {
            "dollar_beta_cents": dollar_beta,
            "target_hedge_quantity": target_quantity,
            "front_month": front.contract_month,
            "hedge_root": self._cfg.hedge_root,
        }
        if analytical_target is not None and analytical_target != target_quantity:
            # Record the unmodulated target so an operator can see the policy
            # chose to under-rebalance this cycle.
            metadata["analytical_target_quantity"] = analytical_target
            metadata["policy_modulated"] = True
        return Signal(
            contract_id=f"{self._cfg.hedge_root}{front.contract_month}",
            side=side,
            quantity=abs(delta),
            price_cents=latest_index_price_cents,
            edge_cents=0,  # Beta hedge is variance reduction, not alpha
            model_prob=0.5,
            confidence=1.0,  # Mechanical — full confidence in the hedge math
            strategy=self.name,
            domain="futures",
            metadata=metadata,
        )

    # ------------------------------------------------------------------
    # Learned-policy modulation (ADR-012)
    # ------------------------------------------------------------------

    def _policy_modulated_target(
        self,
        *,
        analytical_target: int,
        current_hedge_quantity: int,
    ) -> int:
        """Scale the move toward ``analytical_target`` by the learned policy.

        Returns the analytical target unchanged when no gated policy is loaded.
        Otherwise the policy's ``|tanh output|`` ∈ [0, 1] is a utilization that
        decides how far to move from the current position toward the analytical
        target this cycle. The result is clamped to the band between the current
        position and the analytical target, so the policy can never overhedge or
        flip the hedge's sign.
        """
        policy = self._load_policy()
        if policy is None or self._normalizer is None:
            return analytical_target

        features = self._build_policy_features(
            current_hedge_quantity=current_hedge_quantity,
            input_dim=policy.input_dim,  # type: ignore[attr-defined]
        )
        x = self._normalizer.normalize(features)  # type: ignore[attr-defined]
        frac = self._forward_policy_scalar(policy, x)  # tanh ∈ [-1, 1]
        util = min(abs(float(frac)), 1.0)

        move = (analytical_target - current_hedge_quantity) * util
        policy_target = current_hedge_quantity + int(round(move))
        lo, hi = sorted((current_hedge_quantity, analytical_target))
        return max(lo, min(hi, policy_target))

    def _load_policy(self):  # type: ignore[no-untyped-def]
        """Lazily load the promoted policy + normalizer; cache the result."""
        if self._policy_loaded:
            return self._policy
        self._policy_loaded = True
        path = self._cfg.policy_path
        norm_path = self._cfg.normalizer_path
        if not path or not norm_path or not Path(path).is_file() or not Path(norm_path).is_file():
            self._policy = None
            self._normalizer = None
            return None
        try:
            from sibyl.trading.hedging.policy_inference import (
                load_normalizer,
                load_policy,
                validate_normalizer_dim,
            )

            self._policy = load_policy(path)
            self._normalizer = load_normalizer(norm_path)
            # A normalizer/policy feature-count mismatch (different window/feature
            # set) must fail closed to analytical, not normalize with the wrong
            # stats — raises ValueError, caught below → analytical baseline.
            validate_normalizer_dim(self._normalizer, self._policy)
            # Stash the raw weights blob for the OCaml kernel path (the nn_forward
            # "net" payload); load_policy validated it, so json.loads can't be the
            # first to fail here.
            self._policy_weights = json.loads(Path(path).read_text())
            logger.info("beta hedge: loaded learned policy from %s", path)
        except (OSError, ValueError, KeyError) as exc:
            logger.warning("beta hedge: policy load failed (%s) — analytical only", exc)
            self._policy = None
            self._normalizer = None
            self._policy_weights = None
        return self._policy

    def _forward_policy_scalar(self, policy, x: np.ndarray) -> float:  # type: ignore[no-untyped-def]
        """Terminal tanh output of the hedge policy for feature vector ``x``.

        Default: the NumPy twin (``policy.forward_scalar``). When
        ``use_kernel_inference`` is set AND the warm sibyl-dx kernel is reachable,
        route the forward pass through the OCaml ``Deep_hedger`` NN
        (``get_kernel().nn_forward``) — the canonical engine, parity-identical to
        the twin — and fall back to the twin on ANY kernel error (binary absent,
        daemon down, malformed response). So flipping the flag changes *where* the
        forward runs, never the hedge it produces.
        """
        if self._cfg.use_kernel_inference and self._policy_weights is not None:
            try:
                from sibyl.ocaml.kernel import get_kernel

                out = get_kernel().nn_forward(self._policy_weights, [x.tolist()])
                return float(out[0][0])
            except Exception as exc:  # noqa: BLE001 — kernel down/absent → NumPy twin
                logger.debug("beta hedge: kernel nn_forward failed (%s) — NumPy twin", exc)
        return float(policy.forward_scalar(x))  # type: ignore[attr-defined]

    def _build_policy_features(self, *, current_hedge_quantity: int, input_dim: int) -> np.ndarray:
        """Build the 8-feature cold-start window matching OCaml ``compute_features``.

        The futures overlay is a linear (gamma=vega=0), perpetual (tte=1.0) book
        with no maintained tick history, so only the hedge ratio carries live
        state; the most-recent slot is populated and the rest zero-padded,
        exactly as the OCaml strategy does on cold start. Feature order:
        ``[log_return, iv, tte_fraction, hedge_ratio, gamma, vega, regime, spread]``.
        """
        out = np.zeros(input_dim, dtype=np.float64)
        hedge_ratio = (
            current_hedge_quantity / self._cfg.max_hedge_contracts
            if self._cfg.max_hedge_contracts > 0
            else 0.0
        )
        out[0] = 0.0  # log_return — no session-open reference here
        out[1] = self._cfg.assumed_iv
        out[2] = 1.0  # tte_fraction — perpetual overlay
        out[3] = hedge_ratio
        out[4] = 0.0  # gamma — linear book
        out[5] = 0.0  # vega — linear book
        out[6] = 0.5  # regime — neutral default
        out[7] = 0.001  # spread proxy
        return out


# ---------------------------------------------------------------------------
# Canonical-book entry point (Phase 3 / WS-D, D1)
# ---------------------------------------------------------------------------
#
# EquityIndexBetaHedge had no production caller — it needs an equity book to
# hedge. These adapters source that book from the canonical book manager
# (``sibyl.ipc.book_state``, PR #796) so the hedger runs from the one shared book
# every other reader uses, instead of having positions threaded in by hand.


def equity_positions_from_book(book: BookState) -> list[Position]:
    """Project a :class:`BookState`'s equity legs to the hedger's ``Position``s.

    Only ``kind == "equity"`` legs are taken (futures/options are the hedge
    sleeve or a different domain — the hedger ignores ``multiplier != 1`` anyway).
    Signed ``quantity`` → ``side`` + magnitude; the ticker for the beta lookup is
    the book leg's ``underlying`` (falling back to the tail of ``instrument_id``,
    e.g. ``equity:SPY`` → ``SPY``).
    """
    out: list[Position] = []
    for bp in book.positions:
        if bp.kind != "equity":
            continue
        ticker = bp.underlying or bp.instrument_id.rsplit(":", 1)[-1]
        out.append(
            Position(
                contract_id=ticker,
                side=Side.BUY if bp.quantity >= 0 else Side.SELL,
                quantity=abs(bp.quantity),
                avg_entry_cents=bp.avg_price_cents,
                multiplier=bp.multiplier,
                domain="equities",
                asset_class="us_equity",
            )
        )
    return out


def hedge_signal_from_book(
    hedger: EquityIndexBetaHedge,
    book: BookState,
    *,
    latest_index_price_cents: int | None,
    current_hedge_quantity: int = 0,
) -> Signal | None:
    """Compute the beta-hedge signal for the equity book read from *book*.

    The production entry point for D1: read the canonical book → project its
    equity legs → ``generate_hedge_signal``. Returns ``None`` when the book has
    no long-equity exposure or the index price is unavailable (the hedger's own
    neutral/insufficient-input guards).
    """
    return hedger.generate_hedge_signal(
        equity_positions_from_book(book),
        current_hedge_quantity=current_hedge_quantity,
        latest_index_price_cents=latest_index_price_cents,
    )
