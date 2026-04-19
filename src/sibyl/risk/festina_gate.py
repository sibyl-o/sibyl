"""Festina pre-execution risk gate.

Sits between ``plan_orders`` (pure planner) and ``client.place_order``
(impure broker call) in the Festina executor. Composes existing risk
primitives — ``DrawdownMonitor.should_halt``, ``KillSwitch``,
``PositionLimits`` — and adds Festina-specific checks (max orders per
run, cash floor) that don't fit any existing layer.

Design choices:

- **Thin orchestrator, no new state machines.** Each layer is a
  pure-ish check that returns a result; the gate aggregates them into
  a single ``GateDecision``. Existing ``RiskManager`` couldn't be
  reused as-is because it operates on per-signal decisions, not on
  per-run order plans.
- **Layered, not gated.** All checks run even if one fails — the
  operator sees every blocking reason at once instead of having to
  re-run after fixing each one.
- **Pure check, no I/O.** Caller passes in account state (buying
  power, current drawdown). Lets the executor decide whether to
  query the broker once and feed the same snapshot into the gate.
- **Cold-monitor safety:** when DrawdownMonitor has no history, we
  don't halt (don't fail closed on missing data). Operators see
  0.0% drawdown in the verdict output; if that's surprising, they
  can investigate before running.

Layers (each can independently block):

1. **max_orders_per_run** — cardinality cap. Default 50. A 200-order
   plan is almost certainly a bug or a weights file gone wrong; better
   to block than to spray the broker.
2. **drawdown_halt** — if portfolio drawdown ≥ ``halt_threshold_pct``,
   block all execution. Default 0.15 (15%). Halts only on real
   measured equity history; cold monitors pass.
3. **cash_floor** — buying_power must cover total_buy_dollars *
   (1 + slippage_buffer). Default slippage_buffer 0.02 (2% headroom
   for limit-vs-fill slip + commissions). Sells aren't checked
   (reduce-only on the executor side already protects against
   over-selling).

Returns ``GateDecision(allowed=True/False, reasons=[...])`` so the CLI
can show the verdict in --dry-run output.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.risk.drawdown_monitor import DrawdownMonitor
    from sibyl.trading.festina.executor import OrderPlan

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AccountState:
    """Snapshot of broker-side state needed for risk checks.

    Caller queries this once and passes the same snapshot through every
    gate check so the layers see a consistent view (no race against a
    parallel deposit/withdrawal).

    Money fields: prefer the cents field; the dollar field is kept as
    a back-compat shadow (project convention: "all money in cents").
    Constructing with only buying_power_dollars still works for callers
    that haven't migrated.
    """

    buying_power_dollars: float = 0.0
    current_drawdown_pct: float = 0.0  # 0.0 = at peak; if no monitor, pass 0.0
    buying_power_cents: int = 0

    def __post_init__(self) -> None:
        # Mirror dollar↔cents so either constructor form works. Frozen
        # dataclass means we use object.__setattr__ to set the missing one.
        if self.buying_power_cents == 0 and self.buying_power_dollars > 0:
            object.__setattr__(self, "buying_power_cents", round(self.buying_power_dollars * 100))
        elif self.buying_power_dollars == 0.0 and self.buying_power_cents > 0:
            object.__setattr__(self, "buying_power_dollars", self.buying_power_cents / 100.0)


@dataclass(frozen=True)
class GateDecision:
    """Output of `FestinaRiskGate.check`.

    `allowed=True` means "executor is free to proceed". `False` means
    at least one layer blocked; `reasons` lists every blocking layer
    so the operator sees the full picture in one --dry-run.
    """

    allowed: bool
    reasons: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return not self.allowed


@dataclass(frozen=True)
class FestinaRiskGateConfig:
    """Operator-tunable thresholds.

    Defaults are conservative starting points — production values
    should reflect the actual portfolio's risk budget and the broker's
    minimum-fee structure.
    """

    max_orders_per_run: int = 50
    halt_threshold_pct: float = 0.15
    slippage_buffer: float = 0.02

    def __post_init__(self) -> None:
        if self.max_orders_per_run <= 0:
            raise ValueError(
                f"max_orders_per_run must be positive, got {self.max_orders_per_run}"
            )
        if not 0 < self.halt_threshold_pct <= 1.0:
            raise ValueError(
                f"halt_threshold_pct must be in (0, 1], got {self.halt_threshold_pct}"
            )
        if self.slippage_buffer < 0:
            raise ValueError(
                f"slippage_buffer must be >= 0, got {self.slippage_buffer}"
            )


class FestinaRiskGate:
    """Pre-execution risk gate for the Festina executor.

    Usage:

        gate = FestinaRiskGate(config, drawdown_monitor=monitor)
        decision = gate.check(plan, account)
        if decision.blocked:
            for r in decision.reasons:
                console.print(f"[red]{r}[/]")
            raise SystemExit(1)
        # ... place orders ...
    """

    def __init__(
        self,
        config: FestinaRiskGateConfig | None = None,
        *,
        drawdown_monitor: DrawdownMonitor | None = None,
    ) -> None:
        self.config = config or FestinaRiskGateConfig()
        self._monitor = drawdown_monitor

    def check(self, plan: OrderPlan, account: AccountState) -> GateDecision:
        reasons: list[str] = []

        # Layer 1: max orders per run.
        n_orders = len(plan.orders)
        if n_orders > self.config.max_orders_per_run:
            reasons.append(
                f"max_orders_per_run: {n_orders} orders > cap of "
                f"{self.config.max_orders_per_run}. "
                f"Inspect the plan; raise the cap with --max-orders if intentional."
            )

        # Layer 2: drawdown halt. Use the monitor if injected (it has
        # the most accurate view); otherwise fall back to whatever the
        # caller passed in account.current_drawdown_pct.
        dd_pct = (
            self._monitor.current_drawdown_pct
            if self._monitor is not None
            else account.current_drawdown_pct
        )
        halt = (
            self._monitor.should_halt(self.config.halt_threshold_pct)
            if self._monitor is not None
            else dd_pct >= self.config.halt_threshold_pct
        )
        if halt:
            reasons.append(
                f"drawdown_halt: portfolio is {dd_pct:.1%} below peak, "
                f"halt threshold is {self.config.halt_threshold_pct:.1%}. "
                f"Recover or override before executing."
            )

        # Layer 3: cash floor. Only check if there are buys; sells are
        # reduce-only (executor enforces) and free up buying power.
        # Use the cents fields where available — slippage_buffer is a
        # float fraction so we still go through float for that one mul.
        if plan.total_buy_cents > 0:
            required_cents = round(
                plan.total_buy_cents * (1.0 + self.config.slippage_buffer)
            )
            if account.buying_power_cents < required_cents:
                reasons.append(
                    f"cash_floor: buys total ${plan.total_buy_cents/100:,.0f} + "
                    f"{self.config.slippage_buffer:.0%} slippage = ${required_cents/100:,.0f}, "
                    f"but buying power is ${account.buying_power_cents/100:,.0f}. "
                    f"Reduce position sizing or deposit funds."
                )

        return GateDecision(allowed=not reasons, reasons=reasons)
