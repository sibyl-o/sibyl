"""Initial / maintenance margin tracking and portfolio utilization snapshots.

The existing 6-layer risk hierarchy (KillSwitch → PositionLimits → VPIN →
LiquidityGate → FeatureHealth → CVaRGate → DriftGate) thinks in cash-outlay
terms: a 5%-of-bankroll position cap means $5,000 of premium on a $100k
account. That's correct for a Kalshi YES contract or a fractional share of
SPY but silently allows 10x notional exposure on ES (initial margin ~5% of
notional). MarginManager is the missing piece: it tracks per-position
initial / maintenance margin requirements, computes portfolio-level
utilization, and surfaces distance-to-liquidation to the kill switch.

Design choices:

* **Source of truth**: ``configs/futures_margins.json`` carries the per-root
  initial and maintenance margin in cents. This is approximate published
  data (CME / IBKR retail Reg-T-equivalent) and is meant to be overridden
  at startup by a broker query in production. For paper trading and Phase 1
  paper-validation the JSON values are sufficient.
* **Cross-product offsets**: a simple correlation-based reduction is used
  for v1. Long ES + short NQ gets a 95% correlation discount, halving the
  combined margin requirement. SPAN scenario margin is deferred to Phase 5
  when notional pressure justifies the implementation cost.
* **Capability isolation**: ``MarginManager`` does not know about Festina,
  the prediction-market plugins, or any specific exchange. It consumes a
  ``Position`` plus an ``Instrument`` (or ``None`` for legacy paths) and
  returns numbers. The wiring layer (``RiskManager`` Layer 2.6 in Phase 1
  follow-up) calls into it.

The dataclass shapes mirror the existing risk-layer convention
(``LiquidityCheckResult``, ``LimitCheckResult``) so a future ``MarginGate``
slots into ``risk_manager.py`` without one-off plumbing.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from sibyl.markets.base import Position
from sibyl.markets.futures_registry import FuturesContractRegistry

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarginRequirement:
    """Initial + maintenance margin for a single position."""

    instrument_root: str  # e.g. "ES"
    quantity: int
    initial_margin_cents: int
    maintenance_margin_cents: int
    overnight_margin_cents: int  # Often = initial × (1 + overnight_buffer_pct)
    source: str = "config"  # "config" | "broker" | "model"


@dataclass(frozen=True)
class MarginSnapshot:
    """Portfolio-level margin state at a point in time."""

    total_equity_cents: int
    initial_margin_used_cents: int  # Sum of per-position initial after offsets
    maintenance_margin_used_cents: int
    free_margin_cents: int
    margin_utilization_pct: float  # initial_used / equity (Decimal-style float ok)
    distance_to_liquidation_cents: int  # equity - maintenance_used
    distance_to_liquidation_pct: float
    per_position: dict[str, MarginRequirement] = field(default_factory=dict)
    cross_offset_cents: int = 0


@dataclass
class MarginConfig:
    """Operator-set thresholds for margin gating + alerting."""

    warning_utilization_pct: float = 0.50  # Log warning above this
    soft_block_utilization_pct: float = 0.70  # Block new opening orders above this
    kill_switch_utilization_pct: float = 0.85  # Trip kill switch above this
    overnight_buffer_pct: float = 0.20  # Add 20% cushion to overnight requirement
    enable_cross_product_offsets: bool = True
    margins_path: Path = field(
        default_factory=lambda: (
            Path(__file__).resolve().parents[3] / "configs" / "futures_margins.json"
        )
    )

    def __post_init__(self) -> None:
        for name in (
            "warning_utilization_pct",
            "soft_block_utilization_pct",
            "kill_switch_utilization_pct",
        ):
            val = getattr(self, name)
            if not (0 < val <= 1):
                raise ValueError(f"{name} must be in (0, 1], got {val}")
        if not (
            self.warning_utilization_pct
            <= self.soft_block_utilization_pct
            <= self.kill_switch_utilization_pct
        ):
            raise ValueError(
                "Margin thresholds must satisfy "
                "warning <= soft_block <= kill_switch; got "
                f"{self.warning_utilization_pct}, "
                f"{self.soft_block_utilization_pct}, "
                f"{self.kill_switch_utilization_pct}"
            )
        if not (0 <= self.overnight_buffer_pct <= 1):
            raise ValueError(
                f"overnight_buffer_pct must be in [0, 1], got {self.overnight_buffer_pct}"
            )


# ---------------------------------------------------------------------------
# MarginManager
# ---------------------------------------------------------------------------


class MarginManager:
    """Loads margin specs and computes portfolio-level margin state."""

    def __init__(
        self,
        config: MarginConfig | None = None,
        registry: FuturesContractRegistry | None = None,
    ) -> None:
        self.config = config or MarginConfig()
        self.registry = registry  # Optional — allows degraded operation in tests
        self._initial: dict[str, int] = {}
        self._maintenance: dict[str, int] = {}
        self._overnight_buffer: dict[str, float] = {}
        self._correlation: dict[tuple[str, str], float] = {}
        self._load()

    def _load(self) -> None:
        path = self.config.margins_path
        if not path.exists():
            logger.warning(
                "Futures margins config not found at %s; MarginManager will return "
                "zero requirements for futures positions until config lands",
                path,
            )
            return
        raw = json.loads(path.read_text())
        for root, body in raw.get("families", {}).items():
            self._initial[root] = int(body["initial_margin_cents"])
            self._maintenance[root] = int(body["maintenance_margin_cents"])
            self._overnight_buffer[root] = float(body.get("overnight_buffer_pct", 0.0))
        offsets_raw = raw.get("correlation_offsets", {})
        for key, val in offsets_raw.items():
            if key == "comment":
                continue
            if "_" not in key:
                continue
            a, b = key.split("_", 1)
            corr = float(val) / 100.0
            self._correlation[(a, b)] = corr
            self._correlation[(b, a)] = corr

    # -- queries ----------------------------------------------------------

    def has_margin_for(self, root: str) -> bool:
        return root in self._initial

    def correlation(self, root_a: str, root_b: str) -> float:
        """Return the absolute pairwise correlation in [0, 1] for cross-product offset.
        Same-root pairs return 1.0; missing pairs return 0.0.
        """
        if root_a == root_b:
            return 1.0
        return self._correlation.get((root_a, root_b), 0.0)

    def requirement(
        self, position: Position, instrument_root: str | None = None
    ) -> MarginRequirement:
        """Return per-position margin requirement.

        The instrument root is inferred from ``position.contract_id`` if not
        provided explicitly. Non-futures positions (prediction markets,
        equities) return zero margin — the existing ``PositionLimitChecker``
        already gates those by cash outlay.
        """
        root = instrument_root or self._infer_root(position)
        qty = abs(position.quantity)
        if root is None or root not in self._initial:
            return MarginRequirement(
                instrument_root=root or "",
                quantity=qty,
                initial_margin_cents=0,
                maintenance_margin_cents=0,
                overnight_margin_cents=0,
                source="non-futures",
            )
        per_contract_initial = self._initial[root]
        per_contract_maint = self._maintenance[root]
        buffer_pct = max(self._overnight_buffer.get(root, 0.0), self.config.overnight_buffer_pct)
        overnight = int(per_contract_initial * (1.0 + buffer_pct))
        return MarginRequirement(
            instrument_root=root,
            quantity=qty,
            initial_margin_cents=per_contract_initial * qty,
            maintenance_margin_cents=per_contract_maint * qty,
            overnight_margin_cents=overnight * qty,
            source="config",
        )

    def snapshot(
        self,
        positions: list[Position],
        equity_cents: int,
    ) -> MarginSnapshot:
        """Aggregate per-position margin requirements into a portfolio snapshot.

        Cross-product offsets reduce combined margin for highly-correlated
        pairs (long ES + short NQ at 95% correlation → ~32% margin reduction
        on the smaller leg). Implementation: sum gross initial margin, then
        subtract a per-pair offset = correlation × min(margin_a, margin_b).
        This intentionally *under*-credits the offset (a true SPAN scenario
        engine would credit more) so v1 is conservative.
        """
        per_pos: dict[str, MarginRequirement] = {}
        gross_initial = 0
        gross_maint = 0
        roots_with_qty: list[tuple[str, int, int]] = []  # (root, signed_qty, initial_per_contract)
        for pos in positions:
            req = self.requirement(pos)
            if req.initial_margin_cents == 0:
                continue
            per_pos[pos.contract_id] = req
            gross_initial += req.initial_margin_cents
            gross_maint += req.maintenance_margin_cents
            signed_qty = pos.quantity * (1 if pos.side.value in ("buy", "yes") else -1)
            per_contract_initial = self._initial[req.instrument_root]
            roots_with_qty.append((req.instrument_root, signed_qty, per_contract_initial))

        offset = 0
        if self.config.enable_cross_product_offsets and len(roots_with_qty) > 1:
            offset = self._compute_offset(roots_with_qty)

        net_initial = max(0, gross_initial - offset)
        free = equity_cents - net_initial
        utilization = net_initial / equity_cents if equity_cents > 0 else 0.0
        distance_cents = equity_cents - gross_maint
        distance_pct = distance_cents / equity_cents if equity_cents > 0 else 0.0

        return MarginSnapshot(
            total_equity_cents=equity_cents,
            initial_margin_used_cents=net_initial,
            maintenance_margin_used_cents=gross_maint,
            free_margin_cents=free,
            margin_utilization_pct=utilization,
            distance_to_liquidation_cents=distance_cents,
            distance_to_liquidation_pct=distance_pct,
            per_position=per_pos,
            cross_offset_cents=offset,
        )

    def would_exceed(
        self,
        positions: list[Position],
        new_position: Position,
        equity_cents: int,
    ) -> tuple[bool, str]:
        """Return (would_block, reason) for a hypothetical new position.

        ``reason`` is empty when the new position fits within the soft-block
        threshold. The kill-switch threshold is intentionally not checked
        here — that is the kill switch's responsibility and runs at a higher
        layer.
        """
        proposed = self.snapshot([*positions, new_position], equity_cents)
        if proposed.margin_utilization_pct > self.config.soft_block_utilization_pct:
            reason = (
                f"margin_soft_block "
                f"(utilization={proposed.margin_utilization_pct:.1%} > "
                f"limit={self.config.soft_block_utilization_pct:.1%})"
            )
            return True, reason
        if proposed.free_margin_cents < 0:
            return True, "margin_insufficient_free"
        return False, ""

    # -- internals --------------------------------------------------------

    def _compute_offset(
        self,
        roots_with_qty: list[tuple[str, int, int]],
    ) -> int:
        """Compute the SPAN-lite correlation offset for a portfolio leg list.

        Iterates over pairs and credits an offset proportional to absolute
        correlation × min-leg-margin × sign-of-correlation-helping. The
        sign rule: opposite-side correlated pairs (long ES + short NQ at
        +0.95 correlation) credit; same-side correlated pairs (long ES +
        long NQ) do not credit because they amplify rather than offset.
        """
        offset = 0
        n = len(roots_with_qty)
        for i in range(n):
            root_a, qty_a, init_a = roots_with_qty[i]
            for j in range(i + 1, n):
                root_b, qty_b, init_b = roots_with_qty[j]
                if (qty_a > 0) == (qty_b > 0):
                    # Same direction — correlation amplifies; no credit
                    continue
                corr = self.correlation(root_a, root_b)
                if corr <= 0:
                    continue
                pair_margin_a = init_a * abs(qty_a)
                pair_margin_b = init_b * abs(qty_b)
                offset += int(corr * min(pair_margin_a, pair_margin_b))
        return offset

    def _infer_root(self, position: Position) -> str | None:
        """Pull the family root out of a position's contract id when possible.

        Convention: futures contract ids land here as ``ESM26``, ``ZNH26``,
        etc. Stripping the trailing 3-character ``[FGHJKMNQUVXZ]NN`` suffix
        yields the root. Non-conforming ids return None.
        """
        cid = position.contract_id
        if len(cid) < 4:
            return None
        # Try root suffix lengths 1-3 (covers ES, ZN, MES, MNQ, M2K, etc.)
        for n in (3, 2, 1):
            if len(cid) <= n:
                continue
            candidate = cid[:-3]  # strip month-code + 2-digit year
            if candidate in self._initial:
                return candidate
        return None
