"""Drift policy + halt rule for the unified positions ledger.

A position has *drift* when its ``local_qty`` / ``local_basis_cents`` differs
from what the broker reports. The schema computes drift as STORED generated
columns; this module decides which drift values are *acceptable noise* and
which warrant a halt.

Policy shape (per-account percentage thresholds + a global cents floor):

    {
        "paper:*":                      {"qty_pct": 0.0, "cents_pct": 0.0},
        "live:equities-alpaca":         {"qty_pct": 5.0, "cents_pct": 5.0},
        "broker-paper:equities-alpaca": {"qty_pct": 5.0, "cents_pct": 5.0},
        "live:kalshi":                  {"qty_pct": 0.0, "cents_pct": 0.0},
    }

Patterns are matched longest-prefix-first against ``account``. ``*`` is a
literal wildcard suffix only. The default policy ships with the values above
plus a 50¢ absolute floor — drifts below that are never escalated regardless
of percentage, since rounding noise on 1¢ contracts can otherwise trip false
positives constantly.

Each :class:`Breach` records the row, the evaluated thresholds, and which
side (qty / cents / both) tripped. The halt rule (Phase 1.5) wraps this
module: write a lesson + chat-action, then mark the affected reconciler
unhealthy until the operator clears the breach.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sibyl.positions.ledger import Position, PositionsLedger

# Hard floor — drift below this in absolute cents is always tolerated.
# Equities positions <$50 simply can't have meaningful percentage drift.
ABSOLUTE_CENTS_FLOOR = 50


@dataclass(frozen=True)
class DriftThresholds:
    """Per-account drift acceptance bounds.

    Both sides are evaluated independently — a position can breach on
    qty alone (broker says 10 shares, we say 12), cents alone (same qty
    but different basis), or both.
    """

    qty_pct: float = 0.0  # max acceptable |drift_qty| / max(local_qty, 1)
    cents_pct: float = 0.0  # max acceptable |drift_cents| / max(local_basis_cents, 1)


# Default policy — the seed values discussed with the operator. Tune in
# config; do not edit module constants for live deployments.
DEFAULT_POLICY: dict[str, DriftThresholds] = {
    "paper:*": DriftThresholds(qty_pct=0.0, cents_pct=0.0),
    "live:equities-alpaca": DriftThresholds(qty_pct=5.0, cents_pct=5.0),
    # 2026-07-17 RC-1: the Alpaca account label is realness-derived, so the
    # SAME broker can surface under either prefix. Same broker API → same
    # rounding noise → same 5%/5% slack; without this entry the renamed
    # account would fall to the zero-tolerance default and any nonzero
    # drift would escalate as CRITICAL. PERMANENT: the realness-derived
    # label can resurface either prefix at any time; do not remove as
    # cleanup.
    "broker-paper:equities-alpaca": DriftThresholds(qty_pct=5.0, cents_pct=5.0),
    "live:kalshi": DriftThresholds(qty_pct=0.0, cents_pct=0.0),
}


def _match_policy(account: str, policy: dict[str, DriftThresholds]) -> DriftThresholds:
    """Longest-prefix match on account, with ``*`` as a wildcard suffix.

    Falls back to ``DriftThresholds()`` (zero tolerance) if nothing matches.
    """
    best: tuple[int, DriftThresholds] | None = None
    for pattern, thresholds in policy.items():
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            if account.startswith(prefix):
                if best is None or len(prefix) > best[0]:
                    best = (len(prefix), thresholds)
        elif account == pattern:
            # Exact matches always win; exit early.
            return thresholds
    return best[1] if best else DriftThresholds()


def _exceeds(value: int, base: int, pct: float) -> bool:
    """True iff |value| exceeds pct of max(base, 1).

    No absolute floor here — it doesn't make sense for qty (a 1-share
    drift on a 10-share position is 10% and should breach). The cents
    floor is applied separately at the caller.
    """
    bound = max(base, 1) * (pct / 100.0)
    return abs(value) > bound


def _cents_exceeds(value: int, base: int, pct: float) -> bool:
    """Like ``_exceeds`` but applies the absolute cents floor.

    Drifts where both the value and the base are below the floor are
    tolerated regardless of percentage — rounding noise on 1¢ contracts
    can otherwise trip false positives constantly.
    """
    if abs(value) <= ABSOLUTE_CENTS_FLOOR and base <= ABSOLUTE_CENTS_FLOOR:
        return False
    return _exceeds(value, base, pct)


@dataclass(frozen=True)
class Breach:
    """One row's drift exceeded its policy."""

    position: Position
    thresholds: DriftThresholds
    qty_breach: bool
    cents_breach: bool

    @property
    def reasons(self) -> list[str]:
        out = []
        if self.qty_breach:
            out.append(
                f"qty drift {self.position.drift_qty} > "
                f"{self.thresholds.qty_pct:.1f}% of {self.position.local_qty}"
            )
        if self.cents_breach:
            out.append(
                f"basis drift {self.position.drift_cents}¢ > "
                f"{self.thresholds.cents_pct:.1f}% of {self.position.local_basis_cents}¢"
            )
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.position.account,
            "contract_id": self.position.contract_id,
            "side": self.position.side,
            "drift_qty": self.position.drift_qty,
            "drift_cents": self.position.drift_cents,
            "qty_breach": self.qty_breach,
            "cents_breach": self.cents_breach,
            "thresholds": {
                "qty_pct": self.thresholds.qty_pct,
                "cents_pct": self.thresholds.cents_pct,
            },
            "reasons": self.reasons,
        }


@dataclass
class DriftReport:
    """Outcome of one drift-policy evaluation pass."""

    n_positions_checked: int = 0
    n_with_drift: int = 0
    breaches: list[Breach] = field(default_factory=list)

    @property
    def has_breach(self) -> bool:
        return bool(self.breaches)

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_positions_checked": self.n_positions_checked,
            "n_with_drift": self.n_with_drift,
            "n_breaches": len(self.breaches),
            "has_breach": self.has_breach,
            "breaches": [b.to_dict() for b in self.breaches],
        }


class DriftEvaluator:
    """Read drift_rows from the ledger, apply policy, return breaches."""

    def __init__(
        self,
        *,
        policy: dict[str, DriftThresholds] | None = None,
        ledger: PositionsLedger | None = None,
    ) -> None:
        self.policy = policy if policy is not None else DEFAULT_POLICY
        self._ledger = ledger or PositionsLedger()

    def evaluate(self) -> DriftReport:
        """Run one pass: pull drift rows, apply policy, return breaches.

        Only rows with non-zero drift hit the partial index, so this is
        O(breaches) not O(positions) at scale.
        """
        report = DriftReport()
        rows = self._ledger.drift_rows()
        for pos in rows:
            report.n_positions_checked += 1
            if pos.drift_qty == 0 and pos.drift_cents == 0:
                # Shouldn't happen given drift_rows filters, but defensive.
                continue
            report.n_with_drift += 1
            thresholds = _match_policy(pos.account, self.policy)
            qty_breach = _exceeds(pos.drift_qty, pos.local_qty, thresholds.qty_pct)
            cents_breach = _cents_exceeds(
                pos.drift_cents, pos.local_basis_cents, thresholds.cents_pct
            )
            if qty_breach or cents_breach:
                report.breaches.append(
                    Breach(
                        position=pos,
                        thresholds=thresholds,
                        qty_breach=qty_breach,
                        cents_breach=cents_breach,
                    )
                )
        return report
