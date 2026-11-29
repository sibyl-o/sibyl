"""Executable weather challengers for the venue-scored tournament (RSI PR-4).

A challenger is a TRANSFORM of what the weather_baseline cohort already recorded
before settlement: the incumbent's P(YES) for each leg and that leg's YES quote mid at
the same pass. It is not a new forecaster, and it never chooses rows: every
challenger is scored on the cells :func:`sibyl.research.weather_fitness.
load_weather_fitness_rows` gives the baseline.

THE FIRST FAMILY (``weather_logit_blend`` v1, operator decision 2026-09-25). For each
priced leg k of an event::

    s_k = σ(a·logit_ε(p_k) + b·logit_ε(m_k) + c),   c = 0,   a, b ∈ [0, 1.5]

The rest-of-ladder cell keeps the incumbent's mass r, and the priced legs share what
is left: ``p'_k = (1 - r)·s_k / Σ_j s_j`` (rule R1e). A per-cell σ-blend alone does not
sum to 1 across a ladder, and the event rule scores cells as independent binaries, so
an unnormalised blend could gain by deleting mass. Measured on production (sibyl-0c,
2026-09-25 01:56Z, 11 events): the unnormalised blend's ladders summed to 0.57-0.98 at
b = 0.5. The rest cell holds legs no quote carried, so its "mid" is not an input. It
was a clamp to 0 on 9 of 9 rest cells, and is None since RSI PR-3a. The family
therefore never reads it, and gives the rest cell exactly the incumbent's mass.

PROVENANCE. θ is committed as :func:`predictor_digest`. The digest covers the family
and its version, θ, ε, the rest rule, the parent model and the fitness epoch of the
incumbent it transforms, and a BEHAVIOURAL probe: the family's outputs on fixed
inputs, computed by the running code. A refactor that moves no output keeps the digest.
A change that moves one breaks every later round of the challenger, which the scorer
then refuses. The deploy SHA is deliberately NOT in the digest, because it would
expire the reference on every deploy. It is recorded beside the digest, in
``params.json``, as provenance. The challenger's name is derived from the digest, so
one θ has exactly one name, and a tried θ can never be registered again under a new
one.

THE BUDGET. A family version may register 12 θ, pre-registered and counted
cumulatively, never reset (operator decision 2026-09-25). The count is the number of
distinct digests among the REGISTRY rows tagged with the family version. It is not the
tournament state file: a new state epoch starts its roster at zero (RSI PR-3a moved
weather to ``_venue_v2.json``), and ``TournamentState.cumulative_trials`` is per file
and counts the baseline too. :func:`register_weather_challenger` writes the registry
row BEFORE the state entry, with the count and the row as one step, and the
tournament refuses a θ that has no row, so every θ that reaches a roster is counted.
RSI PR-3b's multiple-testing correction must read :func:`family_trial_count`, the
same count.

THE FAMILY'S 12 θ (RSI PR-5). :func:`register_family` registers exactly
:data:`FAMILY_THETAS_V1`, and nothing else. That list is hash-committed as
:data:`FAMILY_THETAS_V1_SHA`: sha256 over its 12 SORTED predictor digests, and each
digest carries the behavioural probe. So the commitment also binds the code: if the
family's outputs move, the list no longer describes what would run, and the generator
registers nothing. The list is fixed before any score of its θ can exist, because
scoring is forward-only. Nothing is ever replenished: the generator takes no θ from
anywhere else, the budget equals the list, and a retired θ (its row deprecated)
is still counted. It never re-enters any state epoch, since re-testing
a loser in a fresh state is optional stopping.

NOT HERE (and why):
- RSI PR-3b owns the paired gate and the unlatch. A challenger registered here can be
  scored, but ``WeatherTournament``'s latch still refuses every promotion.
- Serving the transform is RSI S3's (``domains/weather/theta_serving.py``): an opted-in
  book serves the paper_active θ through :func:`committed_predictor` and
  :func:`predict_event`, and keeps loading its pinned parent as ``model_dir``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.research import weather_fitness

if TYPE_CHECKING:
    from sibyl.models.registry import ModelEntry, ModelRegistry
    from sibyl.research.tournament import ChallengerSpec, WeatherTournament

FAMILY = "weather_logit_blend"
FAMILY_VERSION = 1
#: Every registry row of this family version carries this tag, and the budget
#: counts them.
FAMILY_TAG = f"{FAMILY}_v{FAMILY_VERSION}"
CHALLENGER_TAG = "weather_challenger"
#: The incumbent whose recorded P(YES) the family transforms.
PARENT_MODEL_ID = "weather_v2"
#: logit is taken of clip(x, EPS, 1 - EPS). On production 3 of 54 priced P(YES)
#: inputs lay beyond it (2026-09-25 01:56Z).
EPS = 1e-4
#: R1e: the rest cell keeps the incumbent's mass; the priced cells share the rest.
REST_RULE = "incumbent_fixed"
#: The pre-registered box, closed at both ends. c is not sampled.
THETA_BOUNDS: dict[str, tuple[float, float]] = {"a": (0.0, 1.5), "b": (0.0, 1.5)}
C_FIXED = 0.0
FAMILY_BUDGET = 12
NAME_PREFIX = "weather_blend_"

#: The family's 12 points as (w, s): a mixing weight toward the market and a
#: sharpness. This is the operator's decision, 2026-09-25: the consensus of a 7-leg
#: panel (``.claude/handoff/2026-09-24/adjudication_rsi_grid_consult.md``).
#: - An s = 1 spine at w ∈ {0, 1/3, 1/2, 2/3, 3/4, 5/6, 1}. It contains (1, 0), the
#:   incumbent itself (a built-in control that should never lead), and (0, 1), the
#:   market.
#: - Five s probes: (1/2, 5/4), (3/4, 3/4), (3/4, 5/4), (1, 3/4), (1, 5/4).
#: An in-sample look at 11 events informed where the points were PLACED, and nothing
#: else. It is never confirmatory: the forward test's error rate does not depend on how
#: the 12 were chosen before any forward data exists. Exact fractions, so every θ has
#: exactly one representation and the digest carries no float drift. This grid and
#: :data:`FAMILY_THETAS_V1_SHA` are the only places the family lives.
FAMILY_GRID_V1: tuple[tuple[Fraction, Fraction], ...] = (
    (Fraction(0), Fraction(1)),
    (Fraction(1, 3), Fraction(1)),
    (Fraction(1, 2), Fraction(1)),
    (Fraction(2, 3), Fraction(1)),
    (Fraction(3, 4), Fraction(1)),
    (Fraction(5, 6), Fraction(1)),
    (Fraction(1), Fraction(1)),
    (Fraction(1, 2), Fraction(5, 4)),
    (Fraction(3, 4), Fraction(3, 4)),
    (Fraction(3, 4), Fraction(5, 4)),
    (Fraction(1), Fraction(3, 4)),
    (Fraction(1), Fraction(5, 4)),
)


def theta_from_grid(w: Fraction, s: Fraction) -> tuple[float, float]:
    """(a, b) = ((1 − w)·s, w·s), computed exactly and converted to float once."""
    return float((1 - w) * s), float(w * s)


#: The 12 θ of family version 1, as (a, b), derived from :data:`FAMILY_GRID_V1`.
FAMILY_THETAS_V1: tuple[tuple[float, float], ...] = tuple(
    theta_from_grid(w, s) for w, s in FAMILY_GRID_V1
)
#: sha256 over the SORTED predictor digests of :data:`FAMILY_THETAS_V1`
#: (:func:`theta_list_sha`). A literal, so that a changed list, a changed family, or a
#: new incumbent epoch shows up as a mismatch rather than a new commitment.
FAMILY_THETAS_V1_SHA = "6c03f4b4f6f5d2a9101dcdb7c23d98fa3181c8c00577529bd1db073e3abaa3fa"

_PREDICTOR_KEYS = frozenset(
    {
        "family",
        "family_version",
        "theta",
        "eps",
        "rest_rule",
        "parent_model_id",
        "incumbent_epoch",
    }
)


class PredictorError(ValueError):
    """The predictor spec is not one this code can run as registered."""


class PredictorOutputError(RuntimeError):
    """The family produced something that is not a probability distribution."""


class EventShapeError(PredictorOutputError):
    """The event is not one the family can map to a distribution: more than one rest
    cell, no priced cell, or a priced cell without a quote. A PredictorOutputError, so
    a round records it FAIL-CLOSED. A plain ValueError escaped the scorer instead, and
    the round script then SKIPPED the challenger's week rather than record it, so the
    failed week could not end a lead streak (RSI PR-4 r1)."""


class BudgetExhausted(ValueError):
    """The family version has already registered its pre-registered number of θ."""


class RetiredTheta(ValueError):
    """The θ was retired. It stays counted, and it never re-enters any state epoch."""


class FamilyCommitmentError(RuntimeError):
    """The committed θ list no longer matches its sha: the list, the family's code or
    the incumbent epoch changed. Nothing is registered."""


@dataclass(frozen=True)
class Cell:
    """One scored cell of an event: the incumbent's P(YES), the YES mid at the same
    pass (``None`` when the cell has no quote), and whether it is the rest cell."""

    p_inc: float
    mid_yes: float | None
    is_rest: bool


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _incumbent_epoch() -> str:
    # Read at call time, so the digest follows the module that defines the epoch.
    return weather_fitness.WEATHER_FITNESS_EPOCH_UTC.isoformat()


def _real(x: Any, what: str) -> float:
    if isinstance(x, bool) or not isinstance(x, int | float):
        raise PredictorError(f"{what} must be a real number, got {x!r}")
    v = float(x)
    if not math.isfinite(v):
        raise PredictorError(f"{what} must be finite, got {x!r}")
    return v + 0.0  # -0.0 -> 0.0: one value, one spelling, one digest


def validate_predictor(predictor: Any) -> dict[str, Any]:
    """The canonical form of ``predictor``, or :class:`PredictorError`.

    Everything but θ must equal this code's family definition: a predictor written
    for another ε, rest rule, parent or incumbent epoch is a different model.
    """
    if not isinstance(predictor, dict):
        raise PredictorError(f"predictor must be a dict, got {type(predictor).__name__}")
    if set(predictor) != _PREDICTOR_KEYS:
        raise PredictorError(f"predictor keys must be exactly {sorted(_PREDICTOR_KEYS)}")
    fixed = {
        "family": FAMILY,
        "family_version": FAMILY_VERSION,
        "rest_rule": REST_RULE,
        "parent_model_id": PARENT_MODEL_ID,
        "incumbent_epoch": _incumbent_epoch(),
    }
    for key, want in fixed.items():
        got = predictor[key]
        if isinstance(got, bool) or got != want or type(got) is not type(want):
            raise PredictorError(f"predictor {key}={got!r}; this code runs {key}={want!r}")
    if _real(predictor["eps"], "eps") != EPS:
        raise PredictorError(f"predictor eps={predictor['eps']!r}; the family fixes eps={EPS}")
    theta = predictor["theta"]
    if not isinstance(theta, dict) or set(theta) != {"a", "b", "c"}:
        raise PredictorError("theta must be exactly {a, b, c}")
    canon: dict[str, float] = {}
    for key, (lo, hi) in THETA_BOUNDS.items():
        v = _real(theta[key], f"theta.{key}")
        if not lo <= v <= hi:
            raise PredictorError(f"theta.{key}={v!r} is outside the registered box [{lo}, {hi}]")
        canon[key] = v
    if _real(theta["c"], "theta.c") != C_FIXED:
        raise PredictorError(f"theta.c={theta['c']!r}; the first family fixes c = {C_FIXED}")
    canon["c"] = C_FIXED
    return {**fixed, "eps": EPS, "theta": canon}


def canonical_predictor(a: float, b: float) -> dict[str, Any]:
    """The first family's predictor at θ = (a, b), validated."""
    return validate_predictor(
        {
            "family": FAMILY,
            "family_version": FAMILY_VERSION,
            "theta": {"a": a, "b": b, "c": C_FIXED},
            "eps": EPS,
            "rest_rule": REST_RULE,
            "parent_model_id": PARENT_MODEL_ID,
            "incumbent_epoch": _incumbent_epoch(),
        }
    )


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def _logit(x: float, eps: float) -> float:
    x = min(max(x, eps), 1.0 - eps)
    return math.log(x / (1.0 - x))


def clipped_inputs(cells: Sequence[Cell], eps: float = EPS) -> int:
    """How many of the inputs the family reads lie beyond ε, so the clip sets them."""
    n = 0
    for c in cells:
        if c.is_rest:
            continue
        for x in (c.p_inc, c.mid_yes):
            if x is not None and not eps <= x <= 1.0 - eps:
                n += 1
    return n


def predict_event(predictor: dict[str, Any], cells: Sequence[Cell]) -> list[float]:
    """The family's P(YES) for every cell of ONE event, in ``cells``' order.

    Normalisation needs the whole ladder, so the unit is the event, never a leg. At
    most one cell is the rest cell, and it keeps the incumbent's mass exactly. Every
    priced cell must carry a mid: the caller leaves an unquoted event out, and never
    substitutes the incumbent's price for a missing quote. Raises
    :class:`PredictorOutputError` rather than return anything that is not a
    distribution over the cells, and :class:`EventShapeError` (one) for an event it
    cannot transform.
    """
    p = validate_predictor(predictor)
    a, b, c = p["theta"]["a"], p["theta"]["b"], p["theta"]["c"]
    eps = p["eps"]
    rest = [x for x in cells if x.is_rest]
    priced = [x for x in cells if not x.is_rest]
    if len(rest) > 1:
        raise EventShapeError(f"an event has at most one rest cell, got {len(rest)}")
    if not priced:
        raise EventShapeError("an event with no priced cell has nothing to transform")
    for x in priced:
        if x.mid_yes is None:
            raise EventShapeError(
                "a priced cell without a quote: the caller must leave its event out"
            )
    r = rest[0].p_inc if rest else 0.0
    shares = [
        _sigmoid(a * _logit(x.p_inc, eps) + b * _logit(x.mid_yes, eps) + c)  # type: ignore[arg-type]
        for x in priced
    ]
    total = sum(shares)
    # The priced cells share what the incumbent did not put on the rest cell. An
    # over-committed pass (priced mass > 1) has a rest cell of 0, so budget 1.
    budget = max(0.0, 1.0 - r)
    it = iter(shares)
    out = [
        r if x.is_rest else (budget * next(it) / total if total > 0.0 else math.nan) for x in cells
    ]
    if not all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in out):
        raise PredictorOutputError(f"{FAMILY_TAG} produced a non-probability: {out}")
    if abs(sum(out) - 1.0) > 1e-9:
        raise PredictorOutputError(f"{FAMILY_TAG} ladder sums to {sum(out)!r}, not 1")
    return out


#: Fixed inputs for the behavioural probe: a complete ladder, an incomplete one whose
#: rest cell has no quote, and a ladder whose inputs lie beyond ε.
_PROBE_EVENTS: tuple[tuple[Cell, ...], ...] = (
    (Cell(0.10, 0.12, False), Cell(0.55, 0.60, False), Cell(0.35, 0.30, False)),
    (Cell(0.05, 0.02, False), Cell(0.70, 0.81, False), Cell(0.25, None, True)),
    (Cell(0.00005, 0.0, False), Cell(0.99995, 1.0, False)),
)
#: θ at which the family is probed besides the challenger's own, so a change that
#: moves the family anywhere in the box moves every digest.
_PROBE_GRID: tuple[tuple[float, float], ...] = (
    (1.0, 0.0),
    (0.0, 1.0),
    (0.5, 0.5),
    (1.5, 1.5),
    (0.0, 0.0),
)


def probe_digest(predictor: dict[str, Any]) -> str:
    """sha256 of the family's outputs on the probe events, at ``predictor``'s θ and at
    each grid θ, computed by the code running now (through the module's
    :func:`predict_event`, which is what scores a round)."""
    p = validate_predictor(predictor)
    thetas = [(p["theta"]["a"], p["theta"]["b"]), *_PROBE_GRID]
    lines = []
    for a, b in thetas:
        q = {**p, "theta": {"a": a, "b": b, "c": C_FIXED}}
        for event in _PROBE_EVENTS:
            lines.append(",".join(f"{v:.12g}" for v in predict_event(q, event)))
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def predictor_digest(predictor: dict[str, Any]) -> str:
    """The identity of a registered θ: canonical predictor plus behavioural probe."""
    canon = validate_predictor(predictor)
    payload = json.dumps(
        canon | {"probe": probe_digest(canon)}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def challenger_name(digest: str) -> str:
    return f"{NAME_PREFIX}{digest[:12]}"


def check_registrable(spec: ChallengerSpec) -> tuple[dict[str, Any], str]:
    """``(canonical predictor, digest)`` for a spec the tournament may register, or
    ``ValueError``. The caller supplies θ. It may NOT supply the registration time,
    a digest other than the one θ yields, or a name other than the digest's."""
    if spec.predictor is None:
        raise ValueError(
            f"weather challenger {spec.name!r} has no predictor: only an executable "
            "challenger can be scored (RSI PR-4); register it with register_weather_challenger"
        )
    if spec.registered_at is not None:
        raise ValueError(
            "registered_at is stamped by the tournament at registration, never by the caller"
        )
    if spec.parent_model_id != PARENT_MODEL_ID:
        raise ValueError(
            f"parent_model_id={spec.parent_model_id!r}; the family transforms {PARENT_MODEL_ID!r}"
        )
    canon = validate_predictor(spec.predictor)
    digest = predictor_digest(canon)
    if spec.predictor_digest is not None and spec.predictor_digest != digest:
        raise ValueError(f"predictor_digest {spec.predictor_digest!r} is not θ's digest {digest!r}")
    if spec.name != challenger_name(digest):
        raise ValueError(f"name {spec.name!r} must be the digest's, {challenger_name(digest)!r}")
    return canon, digest


def _in_family(rows: Iterable[ModelEntry]) -> dict[str, ModelEntry]:
    return {e.model_id: e for e in rows if e.domain == "weather" and FAMILY_TAG in (e.tags or [])}


def _family_rows(registry: ModelRegistry) -> dict[str, ModelEntry]:
    return _in_family(registry.list_all(domain="weather"))


def _trials(rows: Iterable[ModelEntry]) -> int:
    """DISTINCT θ among the family's rows, by digest. A row without a digest counts on
    its own: an unidentifiable trial is still a trial. Never capped at the budget,
    because the deflation must see every θ that exists, however it got there."""
    return len(
        {
            (e.metrics or {}).get("config_hash") or f"row:{e.model_id}"
            for e in _in_family(rows).values()
        }
    )


def family_trial_count(registry: ModelRegistry) -> int:
    """θ this family version has registered, EVER: the distinct digests among the
    registry rows tagged with it (:func:`_trials`).

    Durable across tournament state epochs by construction, because no state file is
    read. The registry has no delete path in code. The multiple-testing correction
    (RSI PR-3b) reads this same number.
    """
    return _trials(registry.list_all(domain="weather"))


def family_predictors(registry: ModelRegistry) -> dict[str, dict[str, Any]]:
    """Digest -> predictor for every family registry row the committed list reproduces,
    retired rows included: the θ the family matrix predicts on each round's events (RSI
    PR-3b, FOLD 6). No file is read: θ comes from :data:`FAMILY_THETAS_V1`. A row outside
    the committed list (written around the door) has no predictor here, so the matrix
    misses it and the paired gate falls back to Bonferroni over K."""
    committed = {}
    for a, b in FAMILY_THETAS_V1:
        predictor = canonical_predictor(a, b)
        committed[predictor_digest(predictor)] = predictor
    out: dict[str, dict[str, Any]] = {}
    for e in _family_rows(registry).values():
        digest = (e.metrics or {}).get("config_hash")
        if digest in committed:
            out[digest] = committed[digest]
    return out


def _params_record(name: str, predictor: dict[str, Any], digest: str, written_at: str) -> str:
    return (
        json.dumps(
            {
                "name": name,
                "predictor": predictor,
                "predictor_digest": digest,
                "written_at": written_at,
                # Provenance, deliberately OUTSIDE the digest.
                "code_sha": os.environ.get("SIBYL_BUILD_SHA"),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def _ensure_params(row: ModelEntry, predictor: dict[str, Any], digest: str) -> None:
    """The resume half of a registration. A crash between the registry row and the
    artifact left the row without its params.json (RSI PR-4 r1). Written as the first
    registration would have written it, at the row's own path and time. One already
    there is left alone, unless it names another θ."""
    path = Path(row.path) / "params.json"
    if path.exists():
        found = json.loads(path.read_text()).get("predictor_digest")
        if found != digest:
            raise ValueError(f"{path} names digest {found!r}, not the registered {digest!r}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_params_record(row.model_id, predictor, digest, row.registered_at))


def model_entry_for(
    name: str,
    predictor: dict[str, Any],
    digest: str,
    *,
    registered_at: str,
    models_root: Path,
    theta_list_sha: str | None = None,
) -> ModelEntry:
    from sibyl.models.registry import ModelEntry

    metrics: dict[str, Any] = {"config_hash": digest}
    if theta_list_sha is not None:
        metrics["theta_list_sha"] = theta_list_sha
    return ModelEntry(
        model_id=name,
        domain="weather",
        version=1,
        path=str(models_root / name),
        status="experimental",
        trained_at=registered_at,
        registered_at=registered_at,
        n_features=2,
        features=["incumbent_p_yes", "yes_mid"],
        hyperparams=predictor,
        metrics=metrics,
        description=(
            f"{FAMILY_TAG}: a transform of {PARENT_MODEL_ID}'s recorded P(YES) and the YES "
            "mid; θ in hyperparams, identity in metrics.config_hash. Nothing was trained."
        ),
        parent_version=PARENT_MODEL_ID,
        tags=[CHALLENGER_TAG, FAMILY_TAG],
    )


def register_weather_challenger(
    tournament: WeatherTournament,
    registry: ModelRegistry,
    *,
    a: float,
    b: float,
    models_root: Path,
    theta_list_sha: str | None = None,
) -> ChallengerSpec:
    """Register θ = (a, b): the registry row and ``params.json`` first, then the
    tournament's roster entry. Returns the spec as the tournament stored it. This is
    the ONLY way a θ reaches a roster: :meth:`WeatherTournament.register_challenger`
    refuses a predictor without this family's registry row for its digest.

    A θ this family already counted (its row exists with the same digest) spends no
    budget and its row is not rewritten, so re-registering it into a new state epoch
    cannot demote a row that has moved on (to shadow_production, say). A RETIRED θ
    (row deprecated by its deactivation) is refused with :class:`RetiredTheta`, in every epoch.
    Otherwise its missing params.json is restored. Any other θ is refused once
    :data:`FAMILY_BUDGET` distinct θ exist, and the count and the new row are one step
    (:meth:`ModelRegistry.register_counted`), so two writers cannot both spend the
    last slot. ``models_root`` has no default, because a relative default writes into
    whatever checkout the caller runs in (#2328). ``theta_list_sha`` is recorded on a
    NEW row when the generator registers from the committed list.

    THE COMMITMENT (RSI PR-5 r1). θ must be one of :data:`FAMILY_THETAS_V1`, and
    ``theta_list_sha`` must be :data:`FAMILY_THETAS_V1_SHA`
    (:func:`require_committed`). Otherwise a direct call could spend one of the 12
    slots on an off-grid θ, and the generator would then leave the committed family
    permanently incomplete.
    """
    from sibyl.research.tournament import ChallengerSpec

    predictor = canonical_predictor(a, b)
    digest = predictor_digest(predictor)
    name = challenger_name(digest)
    require_committed(digest, theta_list_sha)
    if name in tournament.state.challengers:
        raise ValueError(f"challenger {name!r} already registered")
    existing = _family_rows(registry).get(name)
    if existing is not None:
        if (existing.metrics or {}).get("config_hash") != digest:
            raise ValueError(
                f"registry row {name!r} carries another θ's digest; refusing to reuse it"
            )
        if existing.status == "deprecated":
            raise RetiredTheta(
                f"{name!r} was retired: it stays counted and never re-enters a "
                "tournament (re-testing a loser in a fresh state is optional stopping)"
            )
        stored = (existing.metrics or {}).get("theta_list_sha")
        if stored != FAMILY_THETAS_V1_SHA:
            # The caller's sha is checked above; the ROW's is what was committed when it
            # was counted (RSI PR-5 r2). A row counted under no list, or another one, is
            # not a member of this family's commitment.
            raise ValueError(
                f"registry row {name!r} was counted under theta_list_sha={stored!r}, not "
                f"the committed {FAMILY_THETAS_V1_SHA[:16]}; refusing to resume it"
            )
        _ensure_params(existing, predictor, digest)
    else:
        written_at = _utcnow().isoformat()
        entry = model_entry_for(
            name,
            predictor,
            digest,
            registered_at=written_at,
            models_root=models_root,
            theta_list_sha=theta_list_sha,
        )

        def admit(rows: list[ModelEntry]) -> None:
            # Re-read under the lock: what was true before it is not evidence.
            if name in {e.model_id for e in rows}:
                raise ValueError(
                    f"registry row {name!r} already exists (outside {FAMILY_TAG}, or written "
                    "since this call began); refusing to overwrite it"
                )
            n = _trials(rows)
            if n >= FAMILY_BUDGET:
                raise BudgetExhausted(
                    f"{FAMILY_TAG} has registered {n} of its {FAMILY_BUDGET} θ; the "
                    "budget is cumulative and never reset (operator decision 2026-09-25)"
                )

        registry.register_counted(entry, lock_key=FAMILY_TAG, admit=admit)
        artifact = models_root / name
        artifact.mkdir(parents=True, exist_ok=True)
        (artifact / "params.json").write_text(_params_record(name, predictor, digest, written_at))
    tournament.register_challenger(
        ChallengerSpec(
            name=name,
            parent_model_id=PARENT_MODEL_ID,
            predictor=predictor,
            predictor_digest=digest,
            tags=[CHALLENGER_TAG, FAMILY_TAG],
            notes=f"{FAMILY_TAG} θ=(a={predictor['theta']['a']}, b={predictor['theta']['b']})",
        ),
        registry=registry,
    )
    return next(s for s in tournament.list_challengers(active_only=False) if s.name == name)


def scoring_registry() -> ModelRegistry:
    """The registry a round checks a challenger's family row in: ``ModelRegistry()``
    under this process's environment (``SIBYL_REGISTRY_BACKEND=pg`` on gmk, from the
    weekly unit's EnvironmentFile). A module function, so a test hands in its own."""
    from sibyl.models.registry import ModelRegistry

    return ModelRegistry()


def require_family_row(
    registry: ModelRegistry | None, name: str, digest: str, *, allow_retired: bool = False
) -> None:
    """``ValueError`` unless ``registry`` holds this family's row for ``name`` with
    ``digest``. The door :meth:`WeatherTournament.register_challenger` keeps: a θ that
    reaches a roster without a row escapes the budget and the trial count, and could
    later be resumed with a registration time from before anyone counted it (RSI PR-4
    r1). A RETIRED row (deprecated by its deactivation) is :class:`RetiredTheta` at the
    door too, so no call reaches a roster with a retired θ (RSI PR-5).
    ``allow_retired`` is for a roster entry that is already there."""
    if registry is None:
        raise ValueError(
            f"{name!r}: a weather challenger is registered through "
            "weather_predictor.register_weather_challenger, which writes its registry row "
            "first; register_challenger was given no registry to check"
        )
    rows = _family_rows(registry)
    problem = family_row_problem(rows, name, digest)
    if problem is not None:
        raise ValueError(problem)
    if rows[name].status == "deprecated" and not allow_retired:
        raise RetiredTheta(
            f"{name!r} was retired: it stays counted and never re-enters a "
            "tournament (re-testing a loser in a fresh state is optional stopping)"
        )


def family_row_problem(rows: dict[str, ModelEntry], name: str, digest: str) -> str | None:
    """Why the family's ``rows`` hold no row for ``name`` with ``digest``, or None.

    The rows are PRE-FETCHED by the caller, and this does no I/O, so a caller that
    must tell an unreadable registry from a missing row fetches once and checks here
    (RSI PR-4 r3). It does not judge retirement: the door's retired check is in
    :func:`require_family_row`, and the scorer's in its RETIRED branch
    (``weather_fitness.score_round_for_weather_challenger``)."""
    row = rows.get(name)
    if row is None or (row.metrics or {}).get("config_hash") != digest:
        return (
            f"{name!r} has no {FAMILY_TAG} registry row for digest {digest[:16]}: it would "
            "escape the family's budget and trial count; register it with "
            "register_weather_challenger"
        )
    return None


def committed_predictor(
    rows: dict[str, ModelEntry], committed: dict[str, dict[str, Any]], model_id: str
) -> tuple[str, dict[str, Any]] | str:
    """``(digest, predictor)`` for the family row ``model_id``, or why the running code
    cannot run it: the θ by ``metrics.config_hash`` among the committed family's predictors
    (:func:`family_predictors`), never from the row's hyperparams, with the digest
    recomputed and the row's name and registration checked.

    ``rows`` and ``committed`` are PRE-FETCHED (one registry read) and the row must be in
    ``rows``. No I/O. Shared by the live gate (``weather_live_gate``) and the book's
    serving path (``domains.weather.theta_serving``, RSI S3), so what the gate confirms
    and what the book serves are one θ by construction."""
    row = rows[model_id]
    digest = str((row.metrics or {}).get("config_hash") or "")
    predictor = committed.get(digest)
    if not digest or predictor is None:
        return (
            f"FAIL-CLOSED digest {str(digest)[:16]!r} of {model_id!r} is not one the "
            "committed family reproduces: the running code cannot serve this θ"
        )
    try:
        recomputed = predictor_digest(predictor)
    except (PredictorOutputError, ValueError) as exc:
        return f"FAIL-CLOSED predictor spec: {exc}"
    if recomputed != digest or challenger_name(recomputed) != model_id:
        return (
            f"FAIL-CLOSED predictor digest mismatch: registered {str(digest)[:16]!r} under "
            f"{model_id!r}, the running code computes {recomputed[:16]!r} "
            f"({challenger_name(recomputed)!r})"
        )
    problem = family_row_problem(rows, model_id, digest)
    if problem is not None:
        return f"UNREGISTERED: {problem}"
    return digest, predictor


def committed_digests() -> frozenset[str]:
    """The digests of :data:`FAMILY_THETAS_V1`, as the running code computes them."""
    return frozenset(predictor_digest(canonical_predictor(a, b)) for a, b in FAMILY_THETAS_V1)


def require_committed(digest: str, list_sha: str | None) -> None:
    """``ValueError`` unless θ (by ``digest``) is one of the committed list, registered
    under that list's sha, and the running code still reproduces the sha. A version-1
    θ exists only as a member of the committed family (RSI PR-5 r1)."""
    if list_sha != FAMILY_THETAS_V1_SHA:
        raise ValueError(
            f"theta_list_sha={list_sha!r}: {FAMILY_TAG} registers only under its "
            f"committed list {FAMILY_THETAS_V1_SHA[:16]}"
        )
    if theta_list_sha(FAMILY_THETAS_V1) != FAMILY_THETAS_V1_SHA:
        raise FamilyCommitmentError(
            f"{FAMILY_TAG}'s committed θ list no longer hashes to {FAMILY_THETAS_V1_SHA[:16]} "
            "under the running code"
        )
    if digest not in committed_digests():
        raise ValueError(
            f"θ with digest {digest[:16]} is not in {FAMILY_TAG}'s committed list: a "
            "version-1 θ is registered only as a member of FAMILY_THETAS_V1"
        )


def theta_list_sha(thetas: Sequence[tuple[float, float]]) -> str:
    """sha256 over the SORTED predictor digests of ``thetas``: a commitment to the SET
    of θ, as the running code would score them. Order is not part of it."""
    digests = sorted(predictor_digest(canonical_predictor(a, b)) for a, b in thetas)
    return hashlib.sha256("\n".join(digests).encode()).hexdigest()


def register_family(
    tournament: WeatherTournament, registry: ModelRegistry, *, models_root: Path
) -> list[str]:
    """Register the committed family (:data:`FAMILY_THETAS_V1`) into ``tournament``.
    Returns the names added to THIS roster, which is empty on a re-run.

    The generator (RSI PR-5). It takes no θ from anywhere but the committed list, and
    it registers NOTHING (:class:`FamilyCommitmentError`) unless the list still
    hashes to :data:`FAMILY_THETAS_V1_SHA` under the running code. Idempotent:
    - a θ already on the roster is skipped, but only if the family counted it: its
      entry carries the θ's digest and the registry holds its row. Otherwise nothing
      is registered, because adopting it would keep a registration time from before
      anyone counted it (RSI PR-4 r1). Every such entry is checked BEFORE any write;
    - a θ counted in an earlier state epoch re-enters without spending budget;
    - a retired θ never re-enters.

    PREFLIGHT (RSI PR-5 r1): a family row in the registry whose digest is NOT in the
    committed list (one written around the door) refuses everything, with nothing
    written. It would hold a budget slot the committed family needs.
    """
    if len(FAMILY_THETAS_V1) != FAMILY_BUDGET:
        raise FamilyCommitmentError(
            f"{FAMILY_TAG} lists {len(FAMILY_THETAS_V1)} θ; its budget is {FAMILY_BUDGET}"
        )
    sha = theta_list_sha(FAMILY_THETAS_V1)
    if sha != FAMILY_THETAS_V1_SHA:
        raise FamilyCommitmentError(
            f"{FAMILY_TAG}'s committed θ list hashes to {sha}, not the committed "
            f"{FAMILY_THETAS_V1_SHA}: the list, the family's code or the incumbent epoch "
            "changed, so the list no longer describes what would run. Nothing registered."
        )
    committed = committed_digests()
    foreign = sorted(
        e.model_id
        for e in _family_rows(registry).values()
        if (e.metrics or {}).get("config_hash") not in committed
        or (e.metrics or {}).get("theta_list_sha") != FAMILY_THETAS_V1_SHA
    )
    if foreign:
        raise FamilyCommitmentError(
            f"{FAMILY_TAG} rows outside the committed list, or counted under another "
            f"list's sha: {foreign}. They hold budget slots the committed family needs. "
            "Nothing registered."
        )
    on_roster: set[str] = set()
    for a, b in FAMILY_THETAS_V1:
        digest = predictor_digest(canonical_predictor(a, b))
        name = challenger_name(digest)
        entry = tournament.state.challengers.get(name)
        if entry is None:
            continue
        if entry.get("predictor_digest") != digest:
            raise ValueError(
                f"{name!r} is on the roster under digest {entry.get('predictor_digest')!r}, "
                f"not θ's {digest!r}. Nothing registered."
            )
        require_family_row(registry, name, digest, allow_retired=True)
        on_roster.add(name)
    added: list[str] = []
    for a, b in FAMILY_THETAS_V1:
        name = challenger_name(predictor_digest(canonical_predictor(a, b)))
        if name in on_roster:
            continue
        try:
            register_weather_challenger(
                tournament, registry, a=a, b=b, models_root=models_root, theta_list_sha=sha
            )
        except RetiredTheta:
            continue
        added.append(name)
    return added
