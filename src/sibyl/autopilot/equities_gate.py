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

import math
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
    """The metrics block, or an empty one — never a non-dict.

    `meta.get("metrics") or {}` let a truthy NON-dict (a list, a string) through,
    and every caller then did `.get(...)` on it. `resolve_gate_bar` originally
    guarded that at ITS entry with a comment claiming `decide()` was covered too;
    it was not, because `decide()` reads `_metrics()` directly. Guarding here
    makes the comment true instead of merely reassuring.
    """
    m = meta.get("metrics")
    return m if isinstance(m, dict) else {}


def _invalid_ic_reason(value: Any) -> str:
    """Why ``value`` is not a usable rank IC, or "".

    The INCUMBENT side got a bool/finite/negative/>1 ladder; the candidate's
    `new_ic` got nothing, so `inf` promoted with `ratio=inf` and a string raised
    a TypeError out of `decide()`. Same defect class as the one already fixed,
    on the other operand — an instrumentation failure became a trading decision.
    """
    if isinstance(value, bool):
        return "a boolean is not a measurement"
    if not isinstance(value, (int, float)):
        return f"not a number ({type(value).__name__})"
    v = float(value)
    if not math.isfinite(v):
        return "not finite"
    if v > 1 or v < -1:
        return f"outside [-1, 1] ({v}) — not a rank correlation"
    return ""


def _artifact_unusable_as_bar(m: dict[str, Any]) -> str:
    """Why this artifact's own rank_ic may not stand in for a recipe bar, or "".

    The artifact number is only an honest bar when the weights were FIT and
    SCORED the same way, and that way is the basis being compared on. v7 is the
    counter-example the doctrine is built from: fit on fragmented per-ticker
    cross-sections, scored on the full shared calendar, so its 0.0474 sits below
    its own 0.0563 recipe bar and clearing it proves nothing about the recipe.

    POSITIVE EVIDENCE ONLY. Absent or half-populated provenance is `unknown`,
    not `clean` — before ADR-028, v7's own metadata would have been silent here
    and passed. Note the producer (`equities/trainer.py`) can only ever emit the
    not-handicapped value, since it stamps both fields from one constant; a
    handicap is therefore always hand-recorded, which is precisely why its
    absence cannot be trusted.
    """
    from sibyl.domains.equities.trainer import SAMPLING_BASIS

    basis = m.get("basis")
    trained_on = m.get("artifact_trained_on_basis")
    scored_on = m.get("artifact_scored_on_basis")
    missing = [
        name
        for name, value in (
            ("artifact_trained_on_basis", trained_on),
            ("artifact_scored_on_basis", scored_on),
        )
        if not value
    ]
    if missing:
        return (
            f"provenance is unknown ({', '.join(missing)} not recorded) — an "
            "unrecorded handicap is indistinguishable from none"
        )
    if trained_on != scored_on:
        return (
            f"the artifact is HANDICAPPED (trained_on={trained_on!r} "
            f"scored_on={scored_on!r}) — its rank_ic is depressed by the basis "
            "change"
        )
    if trained_on != basis:
        return (
            f"the artifact was fit and scored on {trained_on!r}, but the "
            f"comparison is on {basis!r} — self-consistent, and still not this "
            "basis"
        )
    if basis != SAMPLING_BASIS:
        # THE FIFTH FAIL-OPEN SHAPE. The three checks above are all EQUALITIES,
        # so `basis == trained == scored == "unknown"` satisfies every one of
        # them and the depressed artifact becomes the bar — a sentinel wearing
        # the provenance the gate asks for. Internal consistency is not
        # validity; the basis has to be the one currently being measured on.
        return (
            f"the artifact's basis {basis!r} is self-consistent but is not the "
            f"current basis {SAMPLING_BASIS!r} — an unrecognised label is not "
            "evidence of comparability"
        )
    return ""


def _rank_ic(meta: dict[str, Any]) -> float:
    m = _metrics(meta)
    return m.get("rank_ic") or m.get("ic") or meta.get("rank_ic") or meta.get("ic") or 0.0


@dataclass(frozen=True)
class BarResolution:
    """A gate bar together with its provenance, or the reason there is none.

    There is deliberately no way to get the number without the provenance:
    ``bar`` is ``None`` whenever ``reason`` is set. Every consumer therefore has
    to decide what to do when the bar cannot be resolved, which is precisely the
    decision that did not exist while ``tournament.py`` carried
    ``baseline_ic = 0.139`` as a bare default — a literal needs no provenance, so
    nothing noticed when ADR-028 retired the measurement it was copied from.
    """

    bar: float | None
    basis: str | None
    reason: str
    source: str

    @property
    def resolved(self) -> bool:
        return self.bar is not None


def resolve_gate_bar(meta: dict[str, Any], *, source: str = "") -> BarResolution:
    """The bar a challenger must clear, or a refusal — never a fallback number.

    GATES ON THE RECIPE, like :func:`decide`. ``gate_bar_rank_ic`` is the
    incumbent's recipe retrained on the current basis; ``metrics.rank_ic`` is
    what the deployed weights score. Falling back to the artifact would install
    the mirror image of the bug this function exists to prevent — a bar that is
    too LOW promotes worse models exactly as reliably as one that is too high
    promotes nothing.

    Fails closed on:

    * a missing ``gate_bar_rank_ic`` — there is no bar, and inventing one is how
      ``0.139`` outlived the measurement it was copied from;
    * a missing or foreign ``gate_bar_basis`` — an unlabelled bar is a claim
      whose measurement is unknown, so clearing it is not evidence;
    * a non-finite or negative bar — a negative bar inverts every ``>=`` that
      consumes it.

    ``invalidated_metrics_pre_2026_08_04`` is never read. The retired and the
    current figures live in the SAME metadata file, so a consumer that walks it
    loosely will eventually find the retired one again.
    """
    from sibyl.domains.equities.trainer import SAMPLING_BASIS

    # `_metrics` now guarantees a dict, so the isinstance check that used to sit
    # here is gone rather than left as a branch nothing takes. A truthy non-dict
    # `metrics` (a list, a string) is normalised to {} at the source, which is
    # also what makes `decide()` safe — the guard was previously HERE with a
    # comment claiming it covered `decide()`, which read `_metrics()` directly.
    m = _metrics(meta)
    # `is not None`, NOT `or` — an explicit 0.0 is a real claim ("this recipe has
    # no measurable skill"), and truthiness would silently replace it.
    bar = m.get("gate_bar_rank_ic")
    if isinstance(bar, bool):
        # `bool` is an `int` subclass, so `float(True) == 1.0` and
        # `float(False) == 0.0` — and a JSON `false` would resolve to a ZERO bar
        # that every challenger clears. Precisely because an explicit 0.0 is
        # honoured as a real claim, a boolean must not be able to counterfeit it.
        return BarResolution(
            None, None, f"gate_bar_rank_ic is a boolean, not a measurement: {bar!r}", source
        )
    if bar is None:
        return BarResolution(
            None,
            None,
            "metrics.gate_bar_rank_ic is absent — the incumbent recipe has no bar "
            "recorded on the current basis (ADR-028)",
            source,
        )
    basis = m.get("gate_bar_basis")
    if not basis:
        return BarResolution(
            None,
            None,
            "metrics.gate_bar_rank_ic is present but gate_bar_basis is not — the "
            "bar's own measurement is unrecorded, so it cannot be shown to be a "
            "like-for-like comparison (ADR-028)",
            source,
        )
    if basis != SAMPLING_BASIS:
        return BarResolution(
            None,
            str(basis),
            f"GATE BAR BASIS MISMATCH bar={basis!r} current={SAMPLING_BASIS!r} — "
            "the bar was measured another way; retrain the incumbent's recipe on "
            "the current basis",
            source,
        )
    try:
        value = float(bar)
    except (TypeError, ValueError):
        return BarResolution(None, str(basis), f"gate_bar_rank_ic is not a number: {bar!r}", source)
    if not math.isfinite(value):
        return BarResolution(None, str(basis), f"gate_bar_rank_ic is not finite: {value!r}", source)
    if value < 0:
        return BarResolution(
            None,
            str(basis),
            f"gate_bar_rank_ic is negative ({value}) — a negative bar inverts every "
            "comparison that consumes it",
            source,
        )
    if value > 1:
        # A rank correlation cannot exceed 1. A decimal slip (5.63 for 0.0563)
        # would otherwise resolve "reliably" and auto-prune every challenger on
        # the board — the too-HIGH direction, which is the direction that made
        # 0.139 unclearable. Fail-closed has to mean closed at both ends.
        return BarResolution(
            None,
            str(basis),
            f"gate_bar_rank_ic exceeds 1.0 ({value}) — not a rank correlation",
            source,
        )
    return BarResolution(value, str(basis), "", source)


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
    #
    # `is not None`, NOT `or`. An explicit `gate_bar_rank_ic: 0.0` is a real claim —
    # "the incumbent recipe has no measurable skill" — and truthiness would silently
    # substitute the artifact's number for it, gating on precisely the value the
    # paragraph above rejects.
    # THE ARTIFACT FALLBACK REQUIRES POSITIVE EVIDENCE, not absent evidence.
    #
    # An earlier revision refused only when a handicap was RECORDED
    # (`artifact_trained_on_basis != artifact_scored_on_basis`) and fell back
    # otherwise. Six panel legs showed that fails open in four reachable shapes:
    # one field present, the other absent; both absent; both equal to each other
    # but NOT to the current basis (a stale-but-self-consistent record); and a
    # matching sentinel like "unknown". Absence of a recorded handicap is not
    # evidence of comparability — before ADR-028, v7 itself would have passed
    # that check.
    #
    # The justification for the permissive version was also wrong, and it is
    # worth recording why, because it was inherited rather than checked:
    # `test_without_a_gate_bar_it_falls_back_to_rank_ic` is docstringed "books
    # that have not been rebaselined still compare on what they have", but it
    # builds its incumbent with a `basis`. A genuinely un-rebaselined book has
    # none and is refused one gate earlier. 17 of the 18 equities books on disk
    # are in exactly that state, so "a blanket refusal would strand the legacy
    # books" was false: they are already refused, for a different and correct
    # reason.
    #
    # What the fallback DOES legitimately serve is a freshly trained incumbent.
    # `trainer.py` stamps `basis` and both artifact fields from one constant but
    # does NOT stamp `gate_bar_rank_ic` (that is recorded by hand at a
    # rebaseline), so every newly fit book has provenance proving it was fit and
    # scored the same way. For such a book the artifact IS the recipe on the
    # current basis, and comparing against it is honest.
    m = _metrics(prod_meta)
    gate_bar = m.get("gate_bar_rank_ic")
    if gate_bar is None:
        refusal = _artifact_unusable_as_bar(m)
        if refusal:
            return GateDecision(
                promote=False,
                reason=(
                    f"NO RECIPE BAR and the artifact cannot stand in for one: "
                    f"{refusal}. Retrain the incumbent's recipe on "
                    f"{m.get('basis')!r} and record gate_bar_rank_ic (ADR-028)"
                ),
            )
    prod_ic = _rank_ic(prod_meta) if gate_bar is None else gate_bar
    if isinstance(prod_ic, bool) or not isinstance(prod_ic, (int, float)):
        return GateDecision(
            promote=False,
            reason=f"incumbent bar is not a measurement: {prod_ic!r}",
        )
    prod_ic = float(prod_ic)
    if not math.isfinite(prod_ic) or prod_ic > 1:
        return GateDecision(
            promote=False,
            reason=f"incumbent bar is not a rank correlation: {prod_ic!r}",
        )

    # THE BAR CARRIES ITS OWN BASIS, and it must be checked separately. The equality
    # test above compares the two ARTIFACTS' bases — but the number actually divided
    # by came from a DIFFERENT run. Leave that unbound and a future rebaseline can
    # re-score the artifact, update `metrics.basis`, forget `gate_bar_rank_ic`, and
    # produce a green-looking ratio against a stale foreign-basis bar: this ADR's own
    # anti-pattern, rebuilt behind a passing check. Prose in `gate_bar_source` is not
    # a substitute for a field a program can compare.
    if gate_bar is not None:
        gate_bar_basis = m.get("gate_bar_basis")
        if not gate_bar_basis:
            return GateDecision(
                promote=False,
                reason=(
                    "gate_bar_rank_ic is present but gate_bar_basis is not — the bar "
                    "came from a different run and its basis is unrecorded, so the "
                    "ratio cannot be shown to be a like-for-like comparison (ADR-028)"
                ),
            )
        if gate_bar_basis != new_basis:
            return GateDecision(
                promote=False,
                reason=(
                    f"GATE BAR BASIS MISMATCH bar={gate_bar_basis!r} "
                    f"candidate={new_basis!r} — the bar was measured another way; "
                    "retrain the incumbent's recipe on the candidate's basis"
                ),
            )

    # NON-POSITIVE BARS ARE REFUSED, not divided by. A negative bar INVERTS the
    # comparison: bar -0.05 against a candidate at -0.10 gives ratio 2.0, which
    # clears 0.95 and promotes a model twice as anti-predictive as the incumbent.
    # `if not prod_ic` caught 0 and absent but not the sign, because a negative float
    # is truthy. Five of six panel legs found this independently.
    if not prod_ic:
        return GateDecision(
            promote=False,
            reason="incumbent rank_ic is 0/absent — refusing to divide by a missing bar",
        )
    if prod_ic < 0:
        return GateDecision(
            promote=False,
            reason=(
                f"incumbent bar is NEGATIVE ({prod_ic:.4f}) — a ratio against it "
                "inverts the comparison and would promote a worse model; the "
                "incumbent needs re-baselining, not a challenger"
            ),
        )

    # THE CANDIDATE SIDE GETS THE SAME LADDER. `prod_ic` was hardened against
    # bool/non-finite/out-of-range in an earlier round and `new_ic` was not, so
    # `inf` promoted with ratio=inf and a string raised a TypeError out of
    # `decide()`. An instrumentation or serialization failure must produce a
    # refusal, never a promotion.
    new_ic_raw = _metrics(new_meta).get("rank_ic", _metrics(new_meta).get("ic"))
    bad_new = _invalid_ic_reason(new_ic_raw)
    if bad_new:
        return GateDecision(
            promote=False,
            reason=f"candidate rank_ic is not a measurement: {bad_new} ({new_ic_raw!r})",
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
    # `decide` is INSIDE the try. It was outside, so a file holding valid JSON that
    # is not an object — `[]`, `"x"`, `null` — parsed fine and then raised
    # AttributeError on `.get`, exiting without a decision line and breaking this
    # function's one contract. The shell greps for that line; a missing answer reads
    # exactly like a considered one.
    try:
        new_meta = json.loads(open(args[0]).read())
        prod_meta = json.loads(open(args[1]).read())
        rendered = decide(new_meta, prod_meta).render()
    except Exception as exc:  # noqa: BLE001 — an unreadable side must not promote
        print(f"could not read metadata ({type(exc).__name__}: {exc})")
        print("PROMOTION_DECISION=REJECT")
        return 1
    print(rendered)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
