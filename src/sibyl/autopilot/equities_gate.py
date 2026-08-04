"""The equities retrain promotion decision — one function, so it can be tested.

This lived as a Python heredoc inside `scripts/retrain_equities_weekly.sh`, where
nothing could exercise it. What it did there, for four months, was divide a fresh
candidate's rank IC by a frozen incumbent value with NO CHECK that the two were
measured the same way:

    prod_ic = _rank_ic(prod) or 0.139      # the invalidated bar, hardcoded
    ratio = new_ic / prod_ic
    PROMOTE if ratio >= 0.95

v7's 0.139 was minted on per-ticker phase-sampled pseudo-cross-sections — 115 names
per period against a 439-name universe — while candidates were scored on whatever
that week's trainer produced. No candidate could clear it, so the gate never fired,
so nobody looked at the bar. That is the ADR-024 / ADR-025 fictional-bar anti-pattern
in its third sighting (ADR-028), and the cure is structural: make the comparison
REFUSE when the two sides are not the same measurement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: A candidate must reach this fraction of the incumbent's IC to promote.
PROMOTE_RATIO = 0.95


@dataclass(frozen=True)
class GateDecision:
    """The outcome, plus WHY — the reason is the point, not the boolean."""

    promote: bool
    reason: str
    new_ic: float | None = None
    prod_ic: float | None = None
    ratio: float | None = None
    basis: str | None = None

    def render(self) -> str:
        """The two lines the shell wrapper greps for."""
        head = self.reason
        if self.ratio is not None:
            head = (
                f"new_ic={self.new_ic:.4f}  prod_ic={self.prod_ic:.4f}  "
                f"ratio={self.ratio:.2%}  basis={self.basis}"
            )
        return f"{head}\nPROMOTION_DECISION={'PROMOTE' if self.promote else 'REJECT'}"


def _metrics(meta: dict[str, Any]) -> dict[str, Any]:
    return meta.get("metrics") or {}


def _rank_ic(meta: dict[str, Any]) -> float:
    m = _metrics(meta)
    return m.get("rank_ic") or m.get("ic") or meta.get("rank_ic") or meta.get("ic") or 0.0


def decide(new_meta: dict[str, Any], prod_meta: dict[str, Any]) -> GateDecision:
    """Promote the candidate over the incumbent?

    FAILS CLOSED on anything it cannot compare honestly:

    * either side missing a ``basis`` — an unlabelled metric is a claim whose
      measurement is unknown, and a ratio against it is not evidence;
    * bases that differ — the ratio would span two different measurements, which
      is precisely the error that made 0.139 an unclearable bar;
    * an absent or zero incumbent IC — there is nothing to divide by, and the old
      code's ``or 0.139`` fallback silently restored the invalidated number at
      exactly the moment the read failed.

    A refusal is a real answer. A ratio across two bases is a number that looks
    like one.
    """
    new_basis = _metrics(new_meta).get("basis")
    prod_basis = _metrics(prod_meta).get("basis")

    if not new_basis or not prod_basis:
        return GateDecision(
            promote=False,
            reason=(
                f"basis missing (new={new_basis!r} prod={prod_basis!r}) — an "
                "unlabelled metric cannot be compared; record the basis first"
            ),
        )
    if new_basis != prod_basis:
        return GateDecision(
            promote=False,
            reason=(
                f"BASIS MISMATCH new={new_basis!r} prod={prod_basis!r} — the ratio "
                "would span two different measurements; re-baseline the incumbent "
                "on the candidate's basis first (ADR-028)"
            ),
        )

    # GATE ON THE RECIPE, REPORT THE ARTIFACT. `gate_bar_rank_ic` is the incumbent's
    # RECIPE retrained on the current basis; `rank_ic` is what the deployed weights
    # actually score. Gating on the artifact would be a second fictional bar in the
    # opposite direction — v7's weights were fit on fragmented cross-sections, so
    # scoring them on the full field handicaps them, and clearing a handicapped
    # number is not evidence of beating the recipe. A bar that is too LOW promotes
    # worse models exactly as reliably as a bar that is too high promotes nothing.
    prod_ic = _metrics(prod_meta).get("gate_bar_rank_ic") or _rank_ic(prod_meta)
    if not prod_ic:
        return GateDecision(
            promote=False,
            reason="incumbent rank_ic is 0/absent — refusing to divide by a missing bar",
        )

    new_ic = _rank_ic(new_meta)
    ratio = new_ic / prod_ic
    return GateDecision(
        promote=ratio >= PROMOTE_RATIO,
        reason="",
        new_ic=new_ic,
        prod_ic=prod_ic,
        ratio=ratio,
        basis=new_basis,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI shim: ``python -m sibyl.autopilot.equities_gate NEW.json PROD.json``."""
    import json
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: equities_gate NEW_METADATA.json PROD_METADATA.json")
        print("PROMOTION_DECISION=REJECT")
        return 2
    try:
        new_meta = json.loads(open(args[0]).read())
        prod_meta = json.loads(open(args[1]).read())
    except Exception as exc:  # noqa: BLE001 — an unreadable side must not promote
        print(f"could not read metadata ({type(exc).__name__}: {exc})")
        print("PROMOTION_DECISION=REJECT")
        return 1
    print(decide(new_meta, prod_meta).render())
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
