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

THE BAR IS IC *AND* IR, UNDER ONE GEOMETRY (2026-10-14). The written policy
(CLAUDE.md, "Equities model policy") compares a challenger against the gate bar's
rank IC AND its IR, but `decide()` compared only the rank IC. On 2026-10-12 the v7
recipe retrained at `--val-years 3` (`models/challengers/equities_v7_vy3`: IC
0.05557, IR 0.9353) printed `PROMOTION_DECISION=PROMOTE` at an IC ratio of 98.70% —
with an IR ratio of 49.75%, half the bar's consistency, promoted on the one number
that cleared. So a PROMOTE
now requires BOTH ratios to reach `PROMOTE_RATIO`, the IR bar is validated like the
IC bar, and the comparison is refused unless the candidate's validation window
(top-level `val_years`) equals the one the bar was measured under
(`metrics.gate_bar_val_years`). The bar recorded no geometry when this landed, so
until it is re-measured under the candidate's `--val-years` and labelled, the
weekly retrain REJECTs with that reason rather than mislabelling a candidate.

THE GEOMETRY IS A FINGERPRINT, NOT ONE FIELD (2026-10-15). `val_years` was the only
part of the split this gate could see; a review found it "cannot see test_months,
train_years, purge/embargo or horizon", so a candidate trained with another test
window, training window or label horizon would have been divided by a bar measured
under a different geometry. The bar now also records `gate_bar_test_months`,
`gate_bar_train_years`, `gate_bar_target_horizon_days` and
`gate_bar_split_algorithm`, and each must EQUAL the candidate's top-level field.
These checks run after every earlier refusal, so the shipped bar still REJECTs with
the `val_years` reason first.

The fingerprint's review (#2562 round 1) found three more blind spots, closed in
the same place and AFTER the four above: `sample_frequency_days` (the sampling
stride sets the IR's per-period basis — a candidate sampled every 7th day against a
bar sampled daily, everything else equal, printed PROMOTE), `expanding_window` (a
bool, exactly; it makes `train_years` inert) and `purge_embargo_days_effective` (the
calendar-day embargo the split actually used). And `split_algorithm` is now an
ALLOWLIST, `SPLIT_ALGORITHMS`: a label nothing produces no longer satisfies the
equality just by matching itself.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

#: A candidate must reach this fraction of the bar's rank IC AND, separately, of
#: the bar's rank-IC IR to promote. Neither ratio can carry the other.
PROMOTE_RATIO = 0.95


@dataclass(frozen=True)
class GateDecision:
    """The outcome, plus WHY — the reason is the point, not the boolean.

    ``prod_ic`` / ``prod_ir`` are the BAR the candidate was divided by (the recipe
    bar, or the artifact standing in for it), not necessarily the deployed
    artifact's own numbers. ``ratio`` is the IC ratio, ``ir_ratio`` the IR one; a
    decision that refused before dividing carries neither.

    ``split_geometry`` is the rest of the fingerprint the two sides were compared
    under, as ``(field, value)`` pairs in check order (``SPLIT_GEOMETRY_FIELDS``).
    It is ONE value per field because a decision that carries it has already
    required the bar's and the candidate's to be equal; a refusal carries ``None``.
    """

    promote: bool
    reason: str
    new_ic: float | None = None
    prod_ic: float | None = None
    ratio: float | None = None
    basis: str | None = None
    new_ir: float | None = None
    prod_ir: float | None = None
    ir_ratio: float | None = None
    new_val_years: int | None = None
    bar_val_years: int | None = None
    split_geometry: tuple[tuple[str, int | bool | str], ...] | None = None

    def render(self) -> str:
        """The two lines the shell wrapper greps for.

        Line 1 is the reason, or — once both ratios exist — what was compared on
        each axis and under which geometry, with the reason (which ratio fell
        short) appended. Line 2 is always the ``PROMOTION_DECISION=`` line.
        """
        head = self.reason
        if self.ratio is not None:
            head = (
                f"new_ic={self.new_ic:.4f}  prod_ic={self.prod_ic:.4f}  "
                f"ratio={self.ratio:.2%}  "
                f"new_ir={self.new_ir:.4f}  prod_ir={self.prod_ir:.4f}  "
                f"ir_ratio={self.ir_ratio:.2%}  basis={self.basis}  "
                f"new_val_years={self.new_val_years}  bar_val_years={self.bar_val_years}"
            )
            for field, value in self.split_geometry or ():
                head = f"{head}  {field}={value}"
            if self.reason:
                head = f"{head}  — {self.reason}"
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

    THE ONE LADDER, used for BOTH operands. The incumbent side had an inline
    bool/finite/>1 ladder and the candidate's `new_ic` had nothing, so `inf`
    promoted with `ratio=inf` and a string raised a TypeError out of `decide()`
    while the same values on the other side were refused. Two ladders drift
    apart — that drift IS the defect — so there is deliberately only one, and
    `decide()` routes both numbers through it before either is divided.

    The type/finiteness half is `_invalid_number_reason`, shared with the IR
    ladder; only the [-1, 1] range is IC-specific.
    """
    bad = _invalid_number_reason(value)
    if bad:
        return bad
    v = float(value)
    if v > 1 or v < -1:
        return f"outside [-1, 1] ({v}) — not a rank correlation"
    return ""


def _invalid_number_reason(value: Any) -> str:
    """Why ``value`` is not a finite real number, or "" — the shared rungs.

    Both the IC and the IR ladders start here, so the two cannot drift on what
    counts as a number at all: a boolean (an ``int`` subclass, so JSON ``false``
    would counterfeit a zero), a non-number, and a non-finite value are refused
    identically wherever they appear.
    """
    if isinstance(value, bool):
        return "a boolean is not a measurement"
    if not isinstance(value, (int, float)):
        return f"not a number ({type(value).__name__})"
    try:
        # JSON parses a long integer literal to an `int`; `float(10**400)` raises.
        finite = math.isfinite(float(value))
    except OverflowError:
        finite = False
    if not finite:
        return "not finite"
    return ""


def _invalid_ir_reason(value: Any) -> str:
    """Why ``value`` is not a usable rank-IC IR, or "".

    The IC ladder minus its range check, through the same shared rungs. An IR is
    a mean over a standard deviation, not a correlation, so it is NOT bounded by
    1 — the v7 recipe bar's IR is above 1 — and applying the IC's [-1, 1] check
    would refuse the bar itself. ``None`` is handled by the caller, which names
    the absent FIELD rather than reporting a ``NoneType``.
    """
    return _invalid_number_reason(value)


def _invalid_val_years_reason(value: Any) -> str:
    """Why ``value`` is not a usable validation geometry (whole years), or "".

    The geometry is compared by EQUALITY, and Python's equality is generous:
    ``True == 1`` and ``3.0 == 3``. So the label has to be a positive ``int`` —
    a boolean, a float, a string or a non-positive count is refused before it is
    compared, the same validity-before-equality rule the basis labels follow.
    """
    return _invalid_whole_count_reason(value, unit="years", window="validation window")


def _invalid_whole_count_reason(value: Any, *, unit: str, window: str) -> str:
    """Why ``value`` is not a positive whole number of ``unit``, or "".

    THE ONE LADDER for every integer part of the split geometry — `val_years`
    and the fingerprint's `test_months`, `train_years`, `target_horizon_days`,
    `sample_frequency_days` and `purge_embargo_days_effective` — so they cannot
    drift on what counts as a count. A boolean is an ``int`` subclass
    (``True == 1``), a float equals its integer (``12.0 == 12``), and either
    would pass the EQUALITY that follows; both are refused here first.
    """
    if isinstance(value, bool):
        return f"a boolean is not a number of {unit}"
    if not isinstance(value, int):
        return f"not a whole number of {unit} ({type(value).__name__})"
    if value < 1:
        return f"{value} {unit} is not a {window}"
    return ""


#: The split algorithms a `split_algorithm` label may name — EXACTLY these
#: spellings, the two `trainer.py` defines (`SPLIT_ALGORITHM_VAL_CAL_PURGE`,
#: `SPLIT_ALGORITHM_WINDOW_PURGE`, added by the window-purge change #2564). A
#: literal here, not an import: this module binds to the trainer lazily, and at
#: the base this landed on the trainer defines neither name. The pin is a test
#: (`test_the_allowlist_is_pinned_to_the_trainers_SPLIT_ALGORITHM_constants`),
#: which goes red if the trainer gains, loses or renames an algorithm.
SPLIT_ALGORITHMS: frozenset[str] = frozenset({"val_cal_purge_v1", "window_purge_v1"})


def _invalid_split_algorithm_reason(value: Any) -> str:
    """Why ``value`` is not a usable split-algorithm label, or "".

    The label is compared by EQUALITY, so — as for the basis labels — it has to
    be text with content: a non-string, a blank, or a placeholder that matches
    itself on both sides is refused before it is compared, each with a reason
    naming the defect.

    Then the ALLOWLIST, which is what actually fails closed (the denylist above
    it is a diagnostic, exactly as for `basis`): the label must BE one of
    `SPLIT_ALGORITHMS`, spelled exactly — no case-folding or stripping. A case
    variant, a padded label, a future version or a plausible invention all match
    themselves and would satisfy the equality while naming no split that ran.
    """
    if not isinstance(value, str):
        return (
            f"not a string ({type(value).__name__}) — a split label has to be text a "
            "program can compare"
        )
    label = value.strip()
    if not label:
        return "blank — a blank label records nothing"
    if label.casefold() in _SENTINEL_BASES:
        return (
            "a placeholder, not a split algorithm — a sentinel that matches on both "
            "sides satisfies the equality while recording nothing"
        )
    if value not in SPLIT_ALGORITHMS:
        return (
            f"not a known split algorithm (exactly one of {sorted(SPLIT_ALGORITHMS)}) — "
            "an unlisted label matches itself while naming no split the trainer runs"
        )
    return ""


def _invalid_window_mode_reason(value: Any) -> str:
    """Why ``value`` is not a usable ``expanding_window`` flag, or "".

    A bool EXACTLY, the type of the trainer's config field. ``0 == False``,
    ``1 == True`` and ``1.0 == True``, so an integer or a float would pass the
    EQUALITY that follows; a string (``"false"``) is not a flag at all. ``False``
    is a value — the fixed window, the common case — never an absence: the
    caller tests absence with ``is None``.
    """
    if not isinstance(value, bool):
        return f"not a boolean ({type(value).__name__}) — the window mode is True or False, exactly"
    return ""


#: The split-geometry fingerprint beyond `val_years`, in the order `decide()` checks
#: it, each with its validator. The candidate records each as a top-level field;
#: a recipe bar records `metrics.gate_bar_<field>`; on the artifact fallback, the
#: artifact's own top-level `<field>` stands in, exactly as its `val_years` does.
#:
#: Producers. `trainer.py` stamps `test_months`, `train_years`,
#: `target_horizon_days` and `sample_frequency_days` from its config today. The
#: window-purge change (#2564) stamps `split_algorithm`, `expanding_window` and
#: `purge_embargo_days_effective` (the calendar-day embargo the split USED: the
#: horizon formula, an explicit `purge_embargo_days` override, or — under
#: `window_purge_v1` — at least its 370-day floor). Until it lands, every candidate
#: is refused naming the first of those it lacks: fail-closed, deliberately, and
#: moot while the shipped bar records no geometry at all (it is refused at
#: `gate_bar_val_years` first).
#:
#: The fold-1 fields (#2562 round 1) are APPENDED after the original four, so
#: every refusal that existed before keeps its reason and its place.
#: `purge_embargo_days_effective` must be POSITIVE: the trainer accepts
#: `purge_embargo_days=0` ("no embargo at any seam"), and the gate refuses that
#: stamp, because a split that leaks the label window is never a like-for-like
#: candidate.
_SPLIT_GEOMETRY: dict[str, Callable[[Any], str]] = {
    "test_months": partial(_invalid_whole_count_reason, unit="months", window="test window"),
    "train_years": partial(_invalid_whole_count_reason, unit="years", window="training window"),
    "target_horizon_days": partial(
        _invalid_whole_count_reason, unit="trading days", window="label horizon"
    ),
    "split_algorithm": _invalid_split_algorithm_reason,
    "sample_frequency_days": partial(
        _invalid_whole_count_reason, unit="trading days", window="sampling stride"
    ),
    "expanding_window": _invalid_window_mode_reason,
    "purge_embargo_days_effective": partial(
        _invalid_whole_count_reason, unit="calendar days", window="purge embargo"
    ),
}
#: The fingerprint's field names, in check order — what a bar re-measure must record
#: as `gate_bar_<field>` beside `gate_bar_val_years`.
SPLIT_GEOMETRY_FIELDS: tuple[str, ...] = tuple(_SPLIT_GEOMETRY)


def invalid_split_geometry_reason(field: str, value: Any) -> str | None:
    """Why ``value`` is not a split geometry ``decide()`` accepts for ``field``, or None.

    THE validator `decide()` applies to each side of every fingerprint field before it
    compares them — the one source of truth, so a bar re-measure
    (`scripts/remeasure_equities_gate_bar.py`) refuses exactly the values the gate
    would refuse, rather than recording a bar the gate rejects forever. Absence is
    the caller's to test (``is None``); a field outside `SPLIT_GEOMETRY_FIELDS` raises
    ``KeyError`` rather than passing unchecked.
    """
    return _SPLIT_GEOMETRY[field](value) or None


#: Labels that LOOK like a recorded basis and record nothing. Every provenance
#: check below is an EQUALITY, so a sentinel that matches on both sides — or on
#: all three fields — satisfies all of them while saying nothing about how either
#: number was measured. Compared case-folded and stripped. The split-algorithm
#: label (`_invalid_split_algorithm_reason`) is refused on the same list.
#:
#: This denylist is a DIAGNOSTIC, not the safety net. It cannot be exhaustive (no
#: denylist can be), and the thing that actually fails closed is the ALLOWLIST —
#: the basis must BE the current `SAMPLING_BASIS`, checked centrally in `decide()`
#: for every label it compares and again at the end of `_artifact_unusable_as_bar`
#: for its own inputs. What the denylist buys is a reason that names the defect —
#: "this is a placeholder" rather than "this is not the current basis" — for the
#: shapes where the provenance fields carry a placeholder while `basis` is real.
#: A foreign-but-genuine label like `per_ticker_phase` must NOT be listed here:
#: it is exactly what a truly handicapped artifact records, and it has to reach
#: the HANDICAPPED branch below rather than being swallowed as invalid.
_SENTINEL_BASES = frozenset({"unknown", "unspecified", "n/a", "na", "none", "null"})


def _invalid_basis_reason(value: Any, field: str) -> str:
    """Why ``value`` is not a usable basis LABEL, or "".

    A basis is a claim about HOW a number was measured, so the label has to be
    text a program can compare and has to carry content. ``"unknown"`` on both
    sides of an equality is not agreement about a measurement; it is two records
    of having not looked.
    """
    if not isinstance(value, str):
        return (
            f"{field}={value!r} is not a string — a basis label has to be text "
            "a program can compare"
        )
    label = value.strip()
    if not label:
        return f"{field} is blank — a blank label records nothing"
    if label.casefold() in _SENTINEL_BASES:
        return (
            f"{field}={value!r} is a placeholder, not a basis — a sentinel that "
            "matches on both sides satisfies every equality check while recording "
            "nothing about how either number was measured"
        )
    return ""


def _artifact_unusable_as_bar(m: dict[str, Any]) -> str:
    """Why this artifact's own rank_ic may not stand in for a recipe bar, or "".

    The artifact number is only an honest bar when the weights were FIT and
    SCORED the same way, and that way is the basis being compared on. v7 is the
    counter-example the doctrine is built from: fit on fragmented per-ticker
    cross-sections, scored on the full shared calendar, so its 0.0474 sits below
    its own 0.0563 recipe bar and clearing it proves nothing about the recipe.

    POSITIVE EVIDENCE ONLY, and VALID evidence. Absent or half-populated
    provenance is `unknown`, not `clean` — before ADR-028, v7's own metadata
    would have been silent here and passed. Every check but the last is an
    EQUALITY, so a label is validated (a real string, not a placeholder, and
    ultimately the current basis) BEFORE it is compared to anything: two records
    of having not looked are not agreement about a measurement.

    The producer (`equities/trainer.py`) stamps the two fields from `TRAINING_BASIS`
    and `SCORING_BASIS`, separate names that are equal today. It therefore emits the
    not-handicapped value for every book it writes, and will keep doing so until
    those two constants diverge — which is the one-line change this check is
    waiting for. Until then a handicap is only ever hand-recorded (v7's was),
    which is precisely why its ABSENCE cannot be read as evidence of none.
    """
    # DEFERRED ON PURPOSE, and it is not the layering inversion it looks like.
    # A panel proposed lifting `SAMPLING_BASIS` into a dependency-free
    # `domains/equities/basis.py` imported at module scope, on the premise that
    # the first `decide()` call otherwise executes trainer.py's lightgbm/sklearn
    # imports. It does not: trainer.py imports only numpy and pandas at module
    # scope (lightgbm and sklearn are function-local). The weight is
    # `domains/equities/__init__.py`, which imports the plugin and therefore
    # pandas — and a submodule import runs that `__init__` too, so a new
    # `basis.py` would not escape it. Binding at module scope would trade a
    # deferred import for a HARD pandas dependency in a module that currently
    # needs only `math` and `dataclasses`, in a CLI shim invoked by
    # `retrain_equities_weekly.sh`. The producer/consumer link stays a single
    # constant either way; only the import site moves.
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
    # VALIDITY BEFORE EQUALITY, and on `basis` TOO. The three checks that follow
    # are all equalities, so a placeholder that matches everywhere passes every
    # one of them. `basis` is validated here rather than trusting `decide()`'s
    # earlier truthiness gate to stay where it is — this helper has to be closed
    # on its own inputs, since a caller that loses that gate would otherwise
    # silently re-open the shape.
    for field, value in (
        ("basis", basis),
        ("artifact_trained_on_basis", trained_on),
        ("artifact_scored_on_basis", scored_on),
    ):
        invalid = _invalid_basis_reason(value, field)
        if invalid:
            return invalid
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
        # THE FIFTH FAIL-OPEN SHAPE. Every other check here is an EQUALITY, so
        # `basis == trained == scored` passes all of them for ANY matching label
        # and the depressed artifact becomes the bar. The sentinel denylist above
        # names the common placeholders, but a denylist can never be complete —
        # `"TBD"`, `"legacy"`, a typo'd label all wear the same disguise. This
        # ALLOWLIST is the closed end: internal consistency is not validity, and
        # the basis has to be the one currently being measured on.
        #
        # `decide()` now applies the same allowlist to every label it compares,
        # so this branch is unreachable THROUGH `decide()` — which is exactly why
        # it stays. A helper that is closed only because its one caller happens
        # to check first is closed by coincidence, and this one is called
        # directly by a test for that reason.
        return (
            f"the artifact's basis {basis!r} is self-consistent but is not the "
            f"current basis {SAMPLING_BASIS!r} — an unrecognised label is not "
            "evidence of comparability"
        )
    return ""


def _rank_ic(meta: dict[str, Any]) -> Any:
    """The rank IC as RECORDED — unvalidated, hence ``Any`` and not ``float``.

    Annotating this ``-> float`` was a claim the body does not make: a book whose
    `rank_ic` is a string or `inf` gets that value back unchanged. `decide()`
    puts the result through `_invalid_ic_reason` before using it, and the honest
    annotation is what makes that step visibly necessary rather than redundant.

    PRESENCE, NOT TRUTHINESS. This was an `or` chain —
    ``m.get("rank_ic") or m.get("ic") or meta.get("rank_ic") or ...`` — which
    made the docstring above false in the one case that matters: a recorded
    ``0.0`` is falsy, so a candidate that measured exactly ZERO skill had its
    reading discarded and a STALE secondary key substituted for it.
    ``{"rank_ic": 0.0, "ic": 0.4}`` resolved to 0.4 and promoted at ratio 7.10.
    The same collapse ran on the incumbent side, where it silently moved the
    divisor. It is the identical defect `resolve_gate_bar` already carries an
    `is not None` comment about for `gate_bar_rank_ic`: an explicit zero is a
    real claim ("no measurable skill"), not a missing one.

    "Nothing found" still maps to 0.0, so the ZERO-divisor refusal in `decide()`
    keeps firing on a genuinely absent incumbent IC. What no longer happens is a
    recorded value being replaced by a different key's.

    A stored ``None`` counts as absent — that is what an unpopulated JSON field
    looks like. A stored ``False`` does NOT: it is present, so it reaches
    `_invalid_ic_reason` and is refused as "a boolean is not a measurement"
    rather than counterfeiting a zero reading.
    """
    m = _metrics(meta)
    for source in (m, meta):
        for key in ("rank_ic", "ic"):
            value = source.get(key)
            if value is not None:
                return value
    return 0.0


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
    * any basis LABEL that is not usable text — a non-string, a blank, or a
      placeholder like ``"unknown"``. Checked on the candidate's basis, the
      incumbent's, and the bar's, BEFORE any of them are compared to each other,
      because a sentinel matches itself and would satisfy every equality below;
    * bases that differ — the ratio would span two different measurements, which
      is precisely the error that made 0.139 an unclearable bar;
    * a basis both sides agree on that is not the CURRENT one — matching labels
      are agreement, not validity, and no denylist of placeholders can be
      complete (``"TBD"``, ``"legacy"``, a typo all match themselves);
    * an absent or zero incumbent IC — there is nothing to divide by, and the old
      code's ``or 0.139`` fallback silently restored the invalidated number at
      exactly the moment the read failed;
    * a bar with no IR — ``metrics.gate_bar_rank_ic_ir`` for a recipe bar, the
      artifact's own ``metrics.rank_ic_ir`` when the artifact stands in for one —
      or an IR bar that is not a finite number, is zero, or is negative; and a
      candidate whose ``metrics.rank_ic_ir`` is absent or not a finite number.
      The bar is IC AND IR; a bar without its IR promotes on the IC alone;
    * a recipe bar recorded by halves — ``gate_bar_rank_ic_ir`` or
      ``gate_bar_val_years`` with no ``gate_bar_rank_ic`` — rather than silently
      comparing on the artifact and dropping the recipe's fields;
    * a validation geometry that is absent on either side, is not a positive
      whole number of years, or differs: the bar's is
      ``metrics.gate_bar_val_years`` (on the fallback, the artifact's top-level
      ``val_years``), the candidate's is its top-level ``val_years``. The
      incumbent's own top-level ``val_years`` is the deployed artifact's and is
      never read as a recipe bar's;
    * the rest of the split-geometry fingerprint (``SPLIT_GEOMETRY_FIELDS``:
      ``test_months``, ``train_years``, ``target_horizon_days``,
      ``split_algorithm``, ``sample_frequency_days``, ``expanding_window``,
      ``purge_embargo_days_effective``), field by field in that order and AFTER
      every check above: absent on either side (the bar first), invalid (the
      integers must be positive whole numbers, the algorithm exactly one of
      ``SPLIT_ALGORITHMS``, the window mode a bool exactly), or not EXACTLY
      equal. The bar's is ``metrics.gate_bar_<field>`` (on the fallback, the
      artifact's top-level ``<field>``), the candidate's its top-level
      ``<field>`` — and, as for ``val_years``, the incumbent's own top-level
      fields are never read as a recipe bar's.

    PROMOTE requires BOTH ``new_ic / bar_ic`` and ``new_ir / bar_ir`` to reach
    ``PROMOTE_RATIO``; a decision that falls short names which.

    A refusal is a real answer. A ratio across two bases is a number that looks
    like one.
    """
    from sibyl.domains.equities.trainer import SAMPLING_BASIS

    m = _metrics(prod_meta)
    new_basis = _metrics(new_meta).get("basis")
    prod_basis = m.get("basis")
    gate_bar = m.get("gate_bar_rank_ic")

    if not new_basis or not prod_basis:
        return GateDecision(
            promote=False,
            reason=(
                f"basis missing (new={new_basis!r} prod={prod_basis!r}) — an "
                "unlabelled metric cannot be compared; record the basis first"
            ),
        )

    # VALIDITY BEFORE EQUALITY, FOR EVERY LABEL THIS FUNCTION COMPARES — and
    # HERE, not only inside `_artifact_unusable_as_bar`.
    #
    # That helper is where all the sentinel/denylist/allowlist work landed, and
    # `decide()` only calls it when `gate_bar_rank_ic` is ABSENT. When a bar IS
    # present — the shape v7, the actual production incumbent, is in — the only
    # basis checks were EQUALITIES (`new != prod`, `gate_bar_basis != new`), and
    # a placeholder that matches everywhere satisfies all of them:
    #
    #     decide(meta(0.060, "unknown"),
    #            meta(0.0474, "unknown", gate_bar_rank_ic=0.0563,
    #                 gate_bar_basis="unknown"))     -> PROMOTE, ratio 1.066
    #
    # Same fail-open shape as the sentinel round before it, on the branch that
    # actually matters. Validating labels centrally is what makes the equalities
    # below mean something: two records of having not looked are not agreement
    # about a measurement, whichever branch resolves the bar.
    labels: list[tuple[str, Any]] = [
        ("candidate basis", new_basis),
        ("incumbent basis", prod_basis),
    ]
    gate_bar_basis = m.get("gate_bar_basis") if gate_bar is not None else None
    if gate_bar_basis:
        # Only a label that is actually THERE is validated here. An ABSENT
        # `gate_bar_basis` has its own, more specific refusal further down ("the
        # bar came from a different run and its basis is unrecorded"), and
        # reporting it as "not a string" would replace a precise diagnosis with
        # a generic one.
        labels.append(("gate_bar_basis", gate_bar_basis))
    for field, value in labels:
        invalid = _invalid_basis_reason(value, field)
        if invalid:
            return GateDecision(promote=False, reason=invalid)

    if new_basis != prod_basis:
        return GateDecision(
            promote=False,
            reason=(
                f"BASIS MISMATCH new={new_basis!r} prod={prod_basis!r} — the ratio "
                "would span two different measurements; re-baseline the incumbent "
                "on the candidate's basis first (ADR-028)"
            ),
        )

    # THE ALLOWLIST, CENTRALLY TOO — and deliberately AFTER the equality above.
    #
    # A denylist of placeholders can never be complete: `"TBD"`, `"legacy"`, a
    # typo'd label all match themselves and wear the same disguise. The closed
    # end is that the basis both sides agree on must BE the one currently being
    # measured on. `_artifact_unusable_as_bar` has carried this check since the
    # sentinel round; it was simply unreachable whenever a recipe bar existed.
    #
    # It runs after the mismatch check on purpose. A genuine foreign label on
    # ONE side (`per_ticker_phase` vs the current basis) is a MISMATCH, and that
    # is the sharper diagnosis; this fires only once both sides already agree,
    # where "they agree" is the whole of the evidence being offered.
    if new_basis != SAMPLING_BASIS:
        return GateDecision(
            promote=False,
            reason=(
                f"both sides record basis {new_basis!r}, which is not the current "
                f"basis {SAMPLING_BASIS!r} — matching labels are agreement, not "
                "validity, and an unrecognised label is not evidence that either "
                "number is comparable (ADR-028)"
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
    # otherwise. Six panel legs showed that fails open in FOUR reachable shapes:
    # one field present, the other absent; both absent; both equal to each other
    # but NOT to the current basis (a stale-but-self-consistent record); and a
    # matching sentinel like "unknown".
    #
    # A FIFTH shape then survived the cure for those four, because that cure
    # tested only EQUALITY and a sentinel matches itself: `basis == trained ==
    # scored == "unknown"` passed every check. Hence "the fifth shape of the
    # four" — four found in one round, a fifth in the next. It is closed by
    # validating labels before comparing them and requiring the current basis.
    #
    # A SIXTH round found that same fifth shape still open, because all of that
    # work lived in `_artifact_unusable_as_bar` and this function only calls it
    # when there is NO recipe bar. It is now closed for both branches, up top.
    # Absence of a recorded handicap is still not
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
        # A HALF-RECORDED RECIPE BAR is not a missing one. The bar is three
        # fields (IC, IR, geometry) plus its labels; with the IC absent this branch
        # would compare on the artifact and silently drop every other `gate_bar_*`
        # field — a label someone wrote, ignored without a trace. ANY of them (a
        # lone `gate_bar_basis` included, #2542 round 1) refuses; a stored null
        # stays absence.
        stray = sorted(k for k, v in m.items() if k.startswith("gate_bar_") and v is not None)
        if stray:
            return GateDecision(
                promote=False,
                reason=(
                    f"the recipe bar is half-recorded: {', '.join(stray)} present but "
                    "gate_bar_rank_ic absent — record the whole bar (IC, IR, geometry) "
                    "or none of it"
                ),
            )
    # ONE VALIDATOR, BOTH OPERANDS. The incumbent side carried its own inline
    # ladder and the candidate side carried none, which is how `inf` promoted
    # with ratio=inf on one side while the other refused it. Two ladders drift;
    # one cannot. `_invalid_ic_reason` is the ladder, and the ZERO and NEGATIVE
    # refusals below stay incumbent-only on purpose — a negative candidate IC is
    # a real (bad) reading to be compared, while a negative DIVISOR inverts the
    # comparison.
    prod_raw = _rank_ic(prod_meta) if gate_bar is None else gate_bar
    bad_prod = _invalid_ic_reason(prod_raw)
    if bad_prod:
        return GateDecision(
            promote=False,
            reason=f"incumbent bar is not a measurement: {bad_prod} ({prod_raw!r})",
        )
    prod_ic = float(prod_raw)

    # THE BAR CARRIES ITS OWN BASIS, and it must be checked separately. The equality
    # test above compares the two ARTIFACTS' bases — but the number actually divided
    # by came from a DIFFERENT run. Leave that unbound and a future rebaseline can
    # re-score the artifact, update `metrics.basis`, forget `gate_bar_rank_ic`, and
    # produce a green-looking ratio against a stale foreign-basis bar: this ADR's own
    # anti-pattern, rebuilt behind a passing check. Prose in `gate_bar_source` is not
    # a substitute for a field a program can compare.
    if gate_bar is not None:
        # `gate_bar_basis` was resolved (and, when present, validated as a LABEL)
        # up top. What is left here is the pair of checks that need the bar to
        # exist: that it declared a basis at all, and that the basis is the
        # candidate's.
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

    # THE CANDIDATE SIDE GETS THE SAME LADDER, through the same function. It is
    # validated on the value `_rank_ic` actually RESOLVES, not on a second
    # lookup: reading the raw key separately meant the validator and the divisor
    # could see different values whenever the two resolutions disagreed (a book
    # carrying `rank_ic` at the top level rather than under `metrics`), which is
    # the same class of drift as having two ladders.
    new_raw = _rank_ic(new_meta)
    bad_new = _invalid_ic_reason(new_raw)
    if bad_new:
        return GateDecision(
            promote=False,
            reason=f"candidate rank_ic is not a measurement: {bad_new} ({new_raw!r})",
        )
    new_ic = float(new_raw)

    # THE IR BAR — the half of the bar this function did not read. The written
    # policy compares a challenger against the bar's rank IC AND its IR; comparing
    # the IC alone is how the v7 recipe at `--val-years 3` printed PROMOTE on
    # 2026-10-12 at IC ratio 98.70% with an IR ratio of 49.75%.
    #
    # The IR bar comes from the SAME source as the IC bar, never a mix: the
    # recipe's `gate_bar_rank_ic_ir` when a recipe bar is recorded, and the
    # artifact's own `rank_ic_ir` when the (provenance-checked) artifact is
    # standing in for the recipe. Likewise the bar's GEOMETRY: the recipe's
    # `gate_bar_val_years`, or — on the fallback — the artifact's top-level
    # `val_years`, which the trainer stamped for the run that measured it. The
    # incumbent's top-level `val_years` is NEVER read as a recipe bar's: it
    # describes the deployed artifact (v7: 1), not the run that minted the bar.
    if gate_bar is None:
        bar_ir_field, bar_ir_raw = "metrics.rank_ic_ir", m.get("rank_ic_ir")
        bar_vy_field, bar_vy_raw = "val_years", prod_meta.get("val_years")
    else:
        bar_ir_field, bar_ir_raw = "metrics.gate_bar_rank_ic_ir", m.get("gate_bar_rank_ic_ir")
        bar_vy_field, bar_vy_raw = "metrics.gate_bar_val_years", m.get("gate_bar_val_years")

    # Same ladder as the IC bar: absent, not a number, zero, negative — each a
    # refusal BEFORE dividing. `None` is absence, as for every other field here.
    if bar_ir_raw is None:
        return GateDecision(
            promote=False,
            reason=(
                f"incumbent bar {bar_ir_field} is absent — the bar is rank IC AND "
                "rank-IC IR, and a bar with no IR would promote on the IC alone; "
                "record the IR the bar was measured at"
            ),
        )
    bad_bar_ir = _invalid_ir_reason(bar_ir_raw)
    if bad_bar_ir:
        return GateDecision(
            promote=False,
            reason=(
                f"incumbent IR bar is not a measurement: {bad_bar_ir} "
                f"({bar_ir_field}={bar_ir_raw!r})"
            ),
        )
    prod_ir = float(bar_ir_raw)
    if prod_ir == 0:
        return GateDecision(
            promote=False,
            reason=f"incumbent IR bar {bar_ir_field} is 0 — refusing to divide by a missing bar",
        )
    if prod_ir < 0:
        return GateDecision(
            promote=False,
            reason=(
                f"incumbent IR bar {bar_ir_field} is NEGATIVE ({prod_ir:.4f}) — a "
                "ratio against it inverts the comparison and would promote a less "
                "consistent model; the bar needs re-measuring, not a challenger"
            ),
        )

    # The candidate's IR: a negative one is a real (bad) reading and is compared,
    # exactly as a negative candidate IC is; only a non-measurement is refused.
    new_ir_raw = _metrics(new_meta).get("rank_ic_ir")
    if new_ir_raw is None:
        return GateDecision(
            promote=False,
            reason=(
                "candidate metrics.rank_ic_ir is absent — the bar is rank IC AND "
                "rank-IC IR, so a candidate with no IR cannot be shown to clear it"
            ),
        )
    bad_new_ir = _invalid_ir_reason(new_ir_raw)
    if bad_new_ir:
        return GateDecision(
            promote=False,
            reason=f"candidate rank_ic_ir is not a measurement: {bad_new_ir} ({new_ir_raw!r})",
        )
    new_ir = float(new_ir_raw)

    # THE VALIDATION GEOMETRY. `--val-years` moves the training and validation
    # windows, so an IC/IR measured under one window is not the bar for a model
    # fit under another: the ratio is like-for-like only when they are EQUAL.
    # Unrecorded is not equal — the bar carried no geometry when this landed, and
    # treating its silence as agreement is the fictional-bar shape again. Validity
    # before equality, as for the basis labels (`True == 1`, `3.0 == 3`).
    new_vy_raw = new_meta.get("val_years")
    if bar_vy_raw is None:
        return GateDecision(
            promote=False,
            reason=(
                f"the bar records no validation geometry ({bar_vy_field} is absent) "
                f"— re-measure the recipe under the candidate's --val-years "
                f"({new_vy_raw!r}) and record gate_bar_val_years"
            ),
        )
    if new_vy_raw is None:
        return GateDecision(
            promote=False,
            reason=(
                "the candidate records no validation geometry (top-level val_years "
                "is absent) — it cannot be shown to share the bar's window"
            ),
        )
    for field, value in ((f"bar {bar_vy_field}", bar_vy_raw), ("candidate val_years", new_vy_raw)):
        bad_vy = _invalid_val_years_reason(value)
        if bad_vy:
            return GateDecision(
                promote=False,
                reason=f"{field}={value!r} is not a validation geometry: {bad_vy}",
            )
    if bar_vy_raw != new_vy_raw:
        return GateDecision(
            promote=False,
            reason=(
                f"VALIDATION GEOMETRY MISMATCH bar {bar_vy_field}={bar_vy_raw} "
                f"candidate val_years={new_vy_raw} — the ratios would compare models "
                "fit and validated on different windows; re-measure the recipe under "
                f"--val-years {new_vy_raw} and record gate_bar_val_years"
            ),
        )

    # THE REST OF THE SPLIT GEOMETRY. `val_years` was the only part of the split
    # this gate could see, so a candidate fit under another test window, training
    # window, label horizon, split algorithm, sampling stride, window mode or
    # embargo would have been divided by a bar measured under a different geometry
    # (the 2026-10-14 review; the last three, #2562 round 1). Each field is
    # compared like `val_years` — same source rule (recipe label, or the artifact's
    # own top-level field on the fallback), absence is not agreement, validity
    # before equality — and the block is APPENDED here, after every earlier
    # refusal, so each of those keeps its reason and its place. Absence is `is
    # None`, never falsiness: `expanding_window: false` is a recorded value.
    matched: list[tuple[str, int | bool | str]] = []
    for field in SPLIT_GEOMETRY_FIELDS:
        if gate_bar is None:
            bar_field, bar_raw = field, prod_meta.get(field)
        else:
            bar_field, bar_raw = f"metrics.gate_bar_{field}", m.get(f"gate_bar_{field}")
        new_raw = new_meta.get(field)
        if bar_raw is None:
            return GateDecision(
                promote=False,
                reason=(
                    f"the bar records no {field} ({bar_field} is absent) — re-measure "
                    f"the recipe under the candidate's {field} ({new_raw!r}) and record "
                    f"gate_bar_{field}"
                ),
            )
        if new_raw is None:
            return GateDecision(
                promote=False,
                reason=(
                    f"the candidate records no {field} (top-level {field} is absent) — "
                    "it cannot be shown to share the bar's split geometry"
                ),
            )
        for side, value in ((f"bar {bar_field}", bar_raw), (f"candidate {field}", new_raw)):
            bad = invalid_split_geometry_reason(field, value)
            if bad:
                return GateDecision(
                    promote=False,
                    reason=f"{side}={value!r} is not a split geometry: {bad}",
                )
        if bar_raw != new_raw:
            return GateDecision(
                promote=False,
                reason=(
                    f"SPLIT GEOMETRY MISMATCH bar {bar_field}={bar_raw!r} candidate "
                    f"{field}={new_raw!r} — the ratios would compare models fit and "
                    f"scored under different splits; re-measure the recipe under the "
                    f"candidate's {field} and record gate_bar_{field}"
                ),
            )
        matched.append((field, bar_raw))

    # BOTH RATIOS, EACH ON ITS OWN. Neither can carry the other: the 2026-10-12
    # candidate cleared on IC and was half the bar on IR.
    ratio = new_ic / prod_ic
    ir_ratio = new_ir / prod_ir
    ic_clears = ratio >= PROMOTE_RATIO
    ir_clears = ir_ratio >= PROMOTE_RATIO
    short = [
        name for name, clears in (("rank_ic", ic_clears), ("rank_ic_ir", ir_clears)) if not clears
    ]
    return GateDecision(
        promote=ic_clears and ir_clears,
        reason=f"below {PROMOTE_RATIO:.0%} of the bar on: {', '.join(short)}" if short else "",
        new_ic=new_ic,
        prod_ic=prod_ic,
        ratio=ratio,
        basis=new_basis,
        new_ir=new_ir,
        prod_ir=prod_ir,
        ir_ratio=ir_ratio,
        new_val_years=int(new_vy_raw),
        bar_val_years=int(bar_vy_raw),
        split_geometry=tuple(matched),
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
