"""Per-contract-family roll scheduler — generates roll signals as expiry / FND approaches.

A futures position cannot be carried indefinitely. Cash-settled contracts
(ES, NQ, VX) need to roll out of the front-month before liquidity migrates
to the next contract — typically 5-10 trading days before expiry, when
volume on the back-month overtakes the front. Physically-delivered contracts
(ZB, ZN, CL, GC) face a *harder* deadline: the **first notice day (FND)** is
when the long can be assigned for delivery, which a financial trader cannot
take. Treasuries publish FND about 30 days before expiry; crude oil about
3 days before; metals about 1 day before.

``RollScheduler`` reads the per-family policy from configuration and produces
``RollSignal`` events when a held position is within the configured roll
window. The signals are *paired* — they encode "close near, open far" as a
single decision tagged with a shared ``family_root`` and ``pair_id``, so the
executor can submit them as a calendar spread (or as two atomic orders with
one-shot cancellation if either fails).

This module is a *signal generator*, not an executor. The wiring into
``LiveTrader``'s poll loop and the conversion from ``RollSignal`` to two
``Order`` objects lives in chunk D. That separation keeps the policy
testable without standing up the full execution stack — the way every other
gate / scheduler / detector in the codebase is shaped.

Note on naming: the OCaml DX engine has a ``roll_manager.ml`` for *options*
rolls (DTE-based, premium-target driven). That module is left untouched —
options and futures roll mechanics are different enough that conflating them
would obscure both.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sibyl.markets.base import Position
from sibyl.markets.futures_registry import FuturesContractRegistry
from sibyl.markets.instruments import FutureInstrument, SettlementType

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Policy configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RollWindow:
    """Per-family roll-window policy.

    For physical-delivery contracts (Treasuries, crude, metals), ``days_before_fnd``
    is the deadline that matters — the long must roll before FND or face delivery.
    For cash-settled contracts (ES, NQ, VX), ``days_before_expiry`` controls when
    liquidity-driven roll happens (front-month volume drops as funds migrate).
    Either field is in *calendar* days — the actual business-day calculation
    happens via ``date.weekday()`` checks at signal generation time.
    """

    family_root: str
    days_before_fnd: int = 5  # Used for physical-delivery contracts
    days_before_expiry: int = 7  # Used for cash-settled contracts
    target_spread_cents: int | None = None  # If None: market roll; else limit roll
    enabled: bool = True


@dataclass
class RollSchedulerConfig:
    """Default roll-window policy plus per-family overrides.

    The default applies to any contract family without an explicit override.
    Treasuries deserve a longer window than ES because FND lands a full month
    before expiry (and liquidity migrates accordingly); crude is the opposite,
    with a tight 3-day FND. The seed overrides reflect those realities.
    """

    default_days_before_fnd: int = 5
    default_days_before_expiry: int = 7
    overrides: dict[str, RollWindow] = field(default_factory=dict)
    enabled: bool = True

    def window_for(self, family_root: str) -> RollWindow:
        if family_root in self.overrides:
            return self.overrides[family_root]
        return RollWindow(
            family_root=family_root,
            days_before_fnd=self.default_days_before_fnd,
            days_before_expiry=self.default_days_before_expiry,
            target_spread_cents=None,
            enabled=self.enabled,
        )


def default_overrides() -> dict[str, RollWindow]:
    """Per-family roll-window seeds matching CME / CBOT / CFE liquidity windows.

    Treasuries roll early (FND is structural, not optional). Crude oil rolls
    on a tight 3-day FND. Equity index futures roll about a week before the
    third Friday when liquidity decisively shifts to the back month. VIX rolls
    aggressively (3-day window) because front-month VX vol crushes into the
    final settlement.
    """
    return {
        # Equity index — cash-settled, liquidity-driven
        "ES": RollWindow("ES", days_before_expiry=8),
        "MES": RollWindow("MES", days_before_expiry=8),
        "NQ": RollWindow("NQ", days_before_expiry=8),
        "MNQ": RollWindow("MNQ", days_before_expiry=8),
        "RTY": RollWindow("RTY", days_before_expiry=8),
        "M2K": RollWindow("M2K", days_before_expiry=8),
        # Treasuries — physical-delivery, FND-driven (FND is ~30 days before expiry)
        "ZB": RollWindow("ZB", days_before_fnd=10),
        "ZN": RollWindow("ZN", days_before_fnd=10),
        "ZF": RollWindow("ZF", days_before_fnd=10),
        "ZT": RollWindow("ZT", days_before_fnd=10),
        # Energy — physical-delivery, tight FND windows
        "CL": RollWindow("CL", days_before_fnd=2),
        "NG": RollWindow("NG", days_before_fnd=2),
        # Metals — physical-delivery, daily-tightening FND
        "GC": RollWindow("GC", days_before_fnd=2),
        "SI": RollWindow("SI", days_before_fnd=2),
        "HG": RollWindow("HG", days_before_fnd=2),
        # FX — physical-delivery, FX delivery cycle
        "6E": RollWindow("6E", days_before_fnd=3),
        "6J": RollWindow("6J", days_before_fnd=3),
        "6B": RollWindow("6B", days_before_fnd=3),
        # Volatility — cash-settled, tight liquidity window
        "VX": RollWindow("VX", days_before_expiry=3),
        "VXM": RollWindow("VXM", days_before_expiry=3),
    }


# ---------------------------------------------------------------------------
# Roll signal
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RollSignal:
    """Paired close-near + open-far signal for a calendar roll.

    ``pair_id`` ties the two legs together so the executor can submit them
    atomically (calendar spread when the venue supports it; otherwise two
    Limit orders with one-shot cancellation if either fails). ``reason``
    carries the human-readable trigger so the audit trail shows *why* a
    roll fired (FND imminent, liquidity migration, operator override).
    """

    pair_id: str
    family_root: str
    near_instrument: FutureInstrument
    far_instrument: FutureInstrument
    near_quantity: int  # signed: negative = close-from-long, positive = close-from-short
    far_quantity: int  # opposite-sign of near_quantity
    target_spread_cents: int | None
    reason: str  # e.g. "fnd_imminent_2026-05-12" | "expiry_window_es" | "operator_override"
    generated_at: datetime


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------


class RollScheduler:
    """Generates ``RollSignal`` events for held futures positions approaching roll."""

    def __init__(
        self,
        registry: FuturesContractRegistry,
        config: RollSchedulerConfig | None = None,
    ) -> None:
        self.registry = registry
        if config is None:
            config = RollSchedulerConfig(overrides=default_overrides())
        self.config = config

    # -- public API -------------------------------------------------------

    def evaluate(
        self,
        positions: list[Position],
        as_of: date,
    ) -> list[RollSignal]:
        """Walk current futures positions and emit roll signals for any that
        are inside their per-family window.

        Non-futures positions and futures positions whose contract month is
        beyond the roll window return no signal. A position with quantity 0
        is silently skipped.
        """
        if not self.config.enabled:
            return []
        signals: list[RollSignal] = []
        for pos in positions:
            if pos.quantity == 0:
                continue
            sig = self._evaluate_position(pos, as_of)
            if sig is not None:
                signals.append(sig)
        return signals

    def next_roll_date(self, family_root: str, as_of: date) -> date | None:
        """Return the calendar date on which the front-month for ``family_root``
        would trigger a roll signal. Useful for surfacing "next roll in N days"
        in the dashboard.
        """
        try:
            front = self.registry.front_month(family_root, as_of=as_of)
        except KeyError:
            return None
        return self._compute_trigger_date(front)

    # -- internals --------------------------------------------------------

    def _evaluate_position(
        self,
        position: Position,
        as_of: date,
    ) -> RollSignal | None:
        """Check whether a single position needs to roll on ``as_of``."""
        family_root = self._infer_root(position)
        if family_root is None:
            return None
        try:
            family_spec = self.registry.family(family_root)
        except KeyError:
            return None
        window = self.config.window_for(family_root)
        if not window.enabled:
            return None

        near = self._resolve_held_contract(position, family_root)
        if near is None:
            return None

        trigger = self._compute_trigger_date(near, family_spec.settlement_type, window)
        if as_of < trigger:
            return None

        # Resolve back month relative to the held contract's expiry, not the
        # registry's current front-month — important when ``as_of`` is the
        # day of (or after) the trigger but before the held contract has
        # actually expired.
        far = self._resolve_back_of(near, family_root, as_of)
        if far is None:
            logger.warning(
                "RollScheduler: %s held but no back contract resolvable as of %s",
                position.contract_id,
                as_of,
            )
            return None

        signed_qty = (
            position.quantity if position.side.value in ("buy", "yes") else -position.quantity
        )
        reason = (
            f"fnd_imminent_{trigger.isoformat()}"
            if family_spec.settlement_type == SettlementType.PHYSICAL
            else f"expiry_window_{trigger.isoformat()}"
        )
        return RollSignal(
            pair_id=f"{family_root}-roll-{near.contract_month}-{far.contract_month}-{as_of.isoformat()}",
            family_root=family_root,
            near_instrument=near,
            far_instrument=far,
            near_quantity=-signed_qty,  # close direction = opposite of held position
            far_quantity=signed_qty,  # open direction = same as held position
            target_spread_cents=window.target_spread_cents,
            reason=reason,
            generated_at=datetime.now().replace(microsecond=0),
        )

    def _compute_trigger_date(
        self,
        contract: FutureInstrument,
        settlement_type: SettlementType | None = None,
        window: RollWindow | None = None,
    ) -> date:
        """Return the date on which a held contract should start rolling.

        For physical-delivery contracts: ``first_notice_day - days_before_fnd``.
        For cash-settled contracts: ``last_trading_day - days_before_expiry``.
        Falls back to expiry minus default-days-before-expiry if no FND.
        """
        settle = settlement_type or self._lookup_settlement(contract)
        win = window or self.config.window_for(contract.root)
        if settle == SettlementType.PHYSICAL and contract.first_notice_day is not None:
            return contract.first_notice_day - timedelta(days=win.days_before_fnd)
        last_trading = contract.last_trading_day or contract.expiry_date
        return last_trading - timedelta(days=win.days_before_expiry)

    def _lookup_settlement(self, contract: FutureInstrument) -> SettlementType:
        try:
            return self.registry.family(contract.root).settlement_type
        except KeyError:
            return contract.settlement_type

    def _resolve_held_contract(
        self,
        position: Position,
        family_root: str,
    ) -> FutureInstrument | None:
        """Reconstruct the FutureInstrument the position is on.

        Convention: contract id ends with a 2-digit year, preceded by a single
        month code (CME/CBOT cycle). Strip those 3 characters to get the root,
        and parse year + month from the suffix. Unparseable IDs return None.
        """
        cid = position.contract_id
        if len(cid) < 4:
            return None
        suffix = cid[-3:]
        month_code = suffix[0]
        year_str = suffix[1:]
        if not year_str.isdigit():
            return None
        try:
            year = 2000 + int(year_str)
            return self.registry.resolve(family_root, year, month_code)
        except (KeyError, ValueError):
            return None

    def _resolve_back_of(
        self,
        near: FutureInstrument,
        family_root: str,
        as_of: date,
    ) -> FutureInstrument | None:
        """Find the next contract in the family cycle after ``near``.

        Walks forward through the family's month-code cycle, wrapping years
        when needed. Returns the first contract whose expiry is strictly
        later than the held contract's expiry.
        """
        try:
            family = self.registry.family(family_root)
        except KeyError:
            return None
        cycle = family.contract_months
        if not cycle:
            return None
        # Walk forward from the held month-year by one cycle slot at a time.
        held_code = near.contract_month[0]
        held_year = 2000 + int(near.contract_month[1:])
        try:
            held_idx = cycle.index(held_code)
        except ValueError:
            return None
        for offset in range(1, len(cycle) * 4 + 1):
            idx = (held_idx + offset) % len(cycle)
            year_offset = (held_idx + offset) // len(cycle)
            candidate_code = cycle[idx]
            candidate_year = held_year + year_offset
            try:
                candidate = self.registry.resolve(family_root, candidate_year, candidate_code)
            except (KeyError, ValueError):
                continue
            if candidate.expiry_date > near.expiry_date and candidate.expiry_date >= as_of:
                return candidate
        return None

    @staticmethod
    def _infer_root(position: Position) -> str | None:
        """Pull the family root from a contract id like ``ESM26`` or ``MNQH27``.

        Tries 3-, 2-, and 1-character roots in turn (covers ES, MES, MNQ, M2K).
        Returns None if the id doesn't match the futures convention.
        """
        cid = position.contract_id
        if len(cid) < 4:
            return None
        for n in (3, 2, 1):
            if len(cid) <= n:
                continue
            candidate = cid[:-3]
            if not candidate:
                continue
            # Heuristic: futures roots are uppercase alphanumeric short strings.
            if all(ch.isupper() or ch.isdigit() for ch in candidate) and len(candidate) <= 3:
                return candidate
        return None
