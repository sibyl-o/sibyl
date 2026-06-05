"""Multi-leg option exposure limit — net-Greeks per ``leg_group_id`` (Phase 3 / WS-D).

The ordinary :class:`~sibyl.risk.position_limits.PositionLimitChecker` checks each
contract **independently**. For options that's the correlated-bet trap, options
edition: every leg of a collar / iron-condor / opener+hedge can pass its own
size limit while the **combination** is a naked short — a big net delta/gamma/
vega the per-leg checks never see.

This checker groups positions by ``leg_group_id`` (companion legs share one — see
the ADR-012 addendum) and caps the **net** delta/gamma/vega of each group. It is
the risk-side consumer of the canonical book's Greeks seam: it reuses
:func:`sibyl.ipc.book_state.net_greeks_by_leg_group`, so the Greeks come from one
place (derived from the book via a caller-supplied pricer — OCaml owns pricing),
never a second ledger.

Standalone + pure, like the ``position_limits`` sub-checks. Wiring it into
``RiskManager.check_signal`` ahead of any broker submit lands with the option
Execution Engine (next Phase 3 PR); until then this is the tested primitive.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sibyl.ipc.book_state import (
    BookPosition,
    BookState,
    GreeksPricer,
    LegGreeks,
    net_greeks_by_leg_group,
)


@dataclass(frozen=True)
class MultiLegLimitConfig:
    """Absolute net-Greeks caps applied to **each** ``leg_group_id``.

    Greeks aren't fractions of bankroll, so caps are absolute and operator-set
    against the option book's risk budget:

    * ``max_net_abs_delta`` — net directional exposure (share-equivalent).
    * ``max_net_abs_gamma`` — net convexity (delta change per 1pt underlying).
    * ``max_net_abs_vega`` — net vol exposure (currency units per vol point).

    A non-positive cap is operator misconfiguration, not "unlimited" — it raises.
    """

    max_net_abs_delta: float = 100.0
    max_net_abs_gamma: float = 10.0
    max_net_abs_vega: float = 5_000.0

    def __post_init__(self) -> None:
        for name in ("max_net_abs_delta", "max_net_abs_gamma", "max_net_abs_vega"):
            val = getattr(self, name)
            if not (val > 0):
                raise ValueError(f"{name} must be positive, got {val}")

    def cap_for(self, greek: str) -> float:
        return {
            "delta": self.max_net_abs_delta,
            "gamma": self.max_net_abs_gamma,
            "vega": self.max_net_abs_vega,
        }[greek]


@dataclass(frozen=True)
class GroupGreeksBreach:
    """One net-Greek cap breach on one leg group."""

    leg_group_id: str
    greek: str  # "delta" | "gamma" | "vega"
    net_value: float  # signed net of the group
    cap: float  # the |cap| that |net_value| exceeded


@dataclass(frozen=True)
class MultiLegCheckResult:
    """Outcome of a multi-leg net-Greeks check."""

    approved: bool
    breaches: tuple[GroupGreeksBreach, ...] = ()
    net_by_group: dict[str, LegGreeks] = field(default_factory=dict)

    @property
    def reason(self) -> str:
        if self.approved:
            return ""
        return "; ".join(
            f"{b.leg_group_id} net {b.greek}={b.net_value:.4g} exceeds cap {b.cap:.4g}"
            for b in self.breaches
        )


class MultiLegOptionLimitChecker:
    """Caps net delta/gamma/vega per ``leg_group_id`` using book-derived Greeks."""

    def __init__(self, config: MultiLegLimitConfig | None = None, *, pricer: GreeksPricer) -> None:
        self.config = config or MultiLegLimitConfig()
        self._pricer = pricer

    def check(
        self,
        positions: list[BookPosition],
        *,
        spot_by_underlying: dict[str, int] | None = None,
    ) -> MultiLegCheckResult:
        """Cap the net Greeks of every leg group in *positions*.

        A group is approved iff each of |net delta|, |net gamma|, |net vega| is
        within its cap. Empty input → trivially approved.
        """
        if not positions:
            return MultiLegCheckResult(approved=True)

        # Reuse the canonical book's derivation via a transient state (the
        # sequence/writer fields are irrelevant to Greeks — Greeks-on-read).
        state = BookState(
            sequence=0,
            writer_id="risk-multileg-check",
            written_at="",
            spot_by_underlying=spot_by_underlying or {},
            positions=tuple(positions),
        )
        net = net_greeks_by_leg_group(state, self._pricer)

        breaches: list[GroupGreeksBreach] = []
        for group, g in net.items():
            for greek, value in (("delta", g.delta), ("gamma", g.gamma), ("vega", g.vega)):
                cap = self.config.cap_for(greek)
                if abs(value) > cap:
                    breaches.append(
                        GroupGreeksBreach(leg_group_id=group, greek=greek, net_value=value, cap=cap)
                    )
        return MultiLegCheckResult(
            approved=not breaches, breaches=tuple(breaches), net_by_group=net
        )

    def check_with_proposed(
        self,
        existing: list[BookPosition],
        proposed: list[BookPosition],
        *,
        spot_by_underlying: dict[str, int] | None = None,
    ) -> MultiLegCheckResult:
        """Check the book that would result from adding *proposed* to *existing*.

        The point of pre-trade netting: a proposed leg that *reduces* a group's
        net exposure (a hedge) is credited, and one that *grows* it past the cap
        is blocked — neither visible to a per-leg size check.
        """
        return self.check(existing + proposed, spot_by_underlying=spot_by_underlying)
