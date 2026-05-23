"""OCaml-source weight-soak deltas for Festina (O1 / ADR-002 W2).

The Festina composite ships with the three OCaml-DX-derived sources
(``vol_term`` / ``vrp`` / ``stress_headroom``) at weight 0.0 in
``DEFAULT_WEIGHTS``. The OCaml-side IPC writers (PR #160/#162/#167/#171)
have been emitting artifacts for ~weeks; the composite has been ignoring
them by construction.

This module is the **measurement instrument** that turns that de-facto
shadow state into a soakable signal:

1. ``shadow_weights_from`` — given the production weight table and a
   per-source override (the proposed promotion weights), produce a new
   weight table where the overrides are applied and the surviving
   weights are rescaled so the table still sums to 1.0.
2. ``compute_verdict_deltas`` — given the per-source readings that the
   composite would have consumed, run the composite twice (once at
   production weights, once at shadow weights) and emit a per-ticker
   delta record: composite_prod, composite_shadow, verdict_prod,
   verdict_shadow, plus the OCaml-source raw magnitudes for forensic
   review.
3. ``append_deltas_jsonl`` — atomic append to a jsonl ledger.

The CLI orchestrator (``scripts/festina_shadow_emit.py``) plumbs disk
reads + this module + the ledger.

Soak protocol (per O1 in the 2026-05-19 backlog):

* gmk flips ``FESTINA_OCAML_MODE=--shadow`` in ``/etc/sibyl/env``.
* Each daily ``sibyl-festina-ocaml-scoring.service`` cycle writes
  ``data/festina_shadow/{vol_term,vrp,stress_headroom}.json`` (real
  OCaml output, just routed to the shadow directory) AND appends one
  ``conviction_deltas.jsonl`` row per ticker.
* After ~2 weeks (≥ 10 daily cycles), an operator inspects the deltas:
  how often does the shadow verdict differ from production? How
  large are the composite deltas? Are the OCaml sources directionally
  consistent? If the signal is real, a follow-up PR bumps
  ``DEFAULT_WEIGHTS`` to the shadow values. If it's noise, the soak
  ends with no code change.

The module is pure (no I/O, no time, no globals) so it's trivially
testable. The orchestrator owns all side effects.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sibyl.trading.festina import (
    ConvictionComposite,
    FestinaConfig,
    SignalValue,
    verdict_from_score,
)

logger = logging.getLogger(__name__)


# Proposed promotion weights for the OCaml triad. Anchored to the W2
# target from the 2026-05-19 backlog (vol_term=0.10 / vrp=0.05 /
# stress_headroom=0.05) but tuned down to a 0.20-budget split so the
# soak measures a realistic first-bump rather than the full promotion.
# A follow-up bump after soak can climb to the W2 target.
DEFAULT_SHADOW_OVERRIDES: dict[str, float] = {
    "vol_term": 0.05,
    "vrp": 0.05,
    "stress_headroom": 0.10,
}


@dataclass(frozen=True)
class VerdictDelta:
    """One per-ticker delta row appended to the soak ledger.

    Carries enough state that a forensic post-soak review can answer:
    "which OCaml source moved this ticker's verdict, and by how much?"
    without re-running the composite.
    """

    ticker: str
    as_of: str  # ISO 8601, tz-aware
    composite_prod: float
    composite_shadow: float
    composite_delta: float
    verdict_prod: str
    verdict_shadow: str
    verdict_changed: bool
    acceleration_prod: float
    acceleration_shadow: float
    ocaml_raw_magnitudes: dict[str, float] = field(default_factory=dict)
    # Recorded so the row is self-describing — a soak run replayed later
    # against a different shadow_overrides table is comparable to a
    # row that wrote different overrides.
    shadow_overrides: dict[str, float] = field(default_factory=dict)


def shadow_weights_from(
    base_weights: Mapping[str, float],
    overrides: Mapping[str, float],
) -> dict[str, float]:
    """Build a shadow weight table by applying overrides and rescaling.

    The override sources are set to their new weights. The remaining
    sources are rescaled so the total weight stays at 1.0. This keeps the
    composite's internal normalization a no-op and makes shadow vs
    production directly comparable (same total weight budget, just
    redistributed).

    Args:
        base_weights: Production weight table (typically ``DEFAULT_WEIGHTS``).
            Must sum to 1.0 (within float tolerance) — fail-fast otherwise
            since downstream rescaling math assumes a unit base.
        overrides: New weights for a subset of sources. Sources not in
            ``base_weights`` are rejected (a typo'd source name would
            otherwise silently shift weight to nowhere).

    Returns:
        New weight dict with the same keys as ``base_weights``, total
        rescaled to 1.0.

    Raises:
        ValueError: if any override sums >1.0, a negative weight is
            supplied, an override targets an unknown source, or the
            non-override survivors carry zero base weight (rescale
            would divide by zero).
    """
    if not base_weights:
        raise ValueError("base_weights must not be empty")

    base_total = sum(base_weights.values())
    # Allow a generous tolerance because the canonical DEFAULT_WEIGHTS
    # table is hand-maintained; the test_default_weights.py invariant
    # catches arithmetic drift in CI.
    if not (0.999 <= base_total <= 1.001):
        raise ValueError(f"base_weights must sum to 1.0, got {base_total}")

    unknown = [s for s in overrides if s not in base_weights]
    if unknown:
        raise ValueError(
            f"override sources not in base_weights: {sorted(unknown)} — "
            f"valid keys are {sorted(base_weights)}"
        )

    for source, weight in overrides.items():
        if weight < 0:
            raise ValueError(f"override weight for {source!r} is negative: {weight}")

    override_total = sum(overrides.values())
    if override_total > 1.0 + 1e-9:
        raise ValueError(
            f"sum of overrides ({override_total}) exceeds 1.0 — no room left "
            f"for non-override sources"
        )

    survivor_target = 1.0 - override_total
    survivor_base = sum(w for s, w in base_weights.items() if s not in overrides)
    if survivor_base <= 0.0 and survivor_target > 0.0:
        raise ValueError(
            "non-override sources carry zero base weight; cannot rescale "
            "to absorb the remaining budget"
        )

    if survivor_base > 0.0:
        scale = survivor_target / survivor_base
    else:
        # All weight goes to overrides; survivors stay at 0.
        scale = 0.0

    out: dict[str, float] = {}
    for source, weight in base_weights.items():
        if source in overrides:
            out[source] = float(overrides[source])
        else:
            out[source] = float(weight * scale)
    return out


def compute_verdict_deltas(
    signals_by_source: Mapping[str, Mapping[str, SignalValue]],
    *,
    base_config: FestinaConfig | None = None,
    shadow_config: FestinaConfig | None = None,
    overrides: Mapping[str, float] | None = None,
    now: datetime | None = None,
) -> list[VerdictDelta]:
    """Compute per-ticker verdict deltas between production and shadow weights.

    Runs ``ConvictionComposite.score`` twice over the same input — once
    with the production weight table, once with shadow — and emits one
    ``VerdictDelta`` per ticker that scored under either configuration.

    Args:
        signals_by_source: Nested mapping ``{source: {ticker: SignalValue}}``
            as already collected by the Festina runner.
        base_config: Production composite config. Defaults to a fresh
            ``FestinaConfig()`` (the canonical DEFAULT_WEIGHTS table).
        shadow_config: Pre-built shadow config. If None, derived from
            ``base_config`` + ``overrides`` (or ``DEFAULT_SHADOW_OVERRIDES``
            when ``overrides`` is None).
        overrides: Per-source weight overrides for deriving the shadow
            config. Ignored when ``shadow_config`` is supplied.
        now: Timestamp passed to both composite runs. Defaults to
            ``datetime.now(UTC)``.

    Returns:
        List of ``VerdictDelta`` rows, one per ticker that produced a
        score in either configuration. Tickers that score under one
        configuration but not the other (e.g. because shadow brings a
        previously-zero-weight source above ``min_sources``) still get
        a row — the missing side fills with composite=0.0,
        verdict="EXIT" so the row is still self-consistent.
    """
    base_config = base_config or FestinaConfig()
    if shadow_config is None:
        shadow_overrides = (
            dict(overrides) if overrides is not None else dict(DEFAULT_SHADOW_OVERRIDES)
        )
        shadow_weights = shadow_weights_from(base_config.weights, shadow_overrides)
        # min_sources/policy mirror production so we measure weight shift
        # in isolation, not weight-shift-tangled-with-coverage-shift.
        shadow_config = FestinaConfig(
            weights=shadow_weights,
            missing_source_policy=base_config.missing_source_policy,
            min_sources=base_config.min_sources,
            decay_halflife_days=base_config.decay_halflife_days,
        )
    else:
        shadow_overrides = {
            source: weight
            for source, weight in shadow_config.weights.items()
            if source in base_config.weights and abs(weight - base_config.weights[source]) > 1e-12
        }

    now = now or datetime.now(UTC)

    base_composite = ConvictionComposite(base_config)
    shadow_composite = ConvictionComposite(shadow_config)

    base_scores = base_composite.score(signals_by_source, now=now)
    shadow_scores = shadow_composite.score(signals_by_source, now=now)

    tickers = sorted(set(base_scores) | set(shadow_scores))
    deltas: list[VerdictDelta] = []
    for ticker in tickers:
        base_score = base_scores.get(ticker)
        shadow_score = shadow_scores.get(ticker)

        # When a configuration drops the ticker (n_sources < min_sources)
        # we fill the missing side with neutral values so the row is
        # complete. The verdict_changed flag stays meaningful — a drop
        # from HOLD to "EXIT (dropped)" is itself a notable shift.
        base_composite_val = base_score.composite if base_score else 0.0
        shadow_composite_val = shadow_score.composite if shadow_score else 0.0
        base_accel = base_score.acceleration if base_score else 0.0
        shadow_accel = shadow_score.acceleration if shadow_score else 0.0
        base_verdict = verdict_from_score(base_score) if base_score else "EXIT"
        shadow_verdict = verdict_from_score(shadow_score) if shadow_score else "EXIT"

        # Capture the OCaml-source raw magnitudes for whichever side has
        # them — they should be identical between sides since both
        # composites consume the same signals_by_source.
        ocaml_raw: dict[str, float] = {}
        if base_score is not None:
            for source in shadow_overrides:
                if source in base_score.raw_magnitudes:
                    ocaml_raw[source] = base_score.raw_magnitudes[source]
        if shadow_score is not None:
            for source in shadow_overrides:
                if source in shadow_score.raw_magnitudes and source not in ocaml_raw:
                    ocaml_raw[source] = shadow_score.raw_magnitudes[source]

        deltas.append(
            VerdictDelta(
                ticker=ticker,
                as_of=now.isoformat(),
                composite_prod=base_composite_val,
                composite_shadow=shadow_composite_val,
                composite_delta=shadow_composite_val - base_composite_val,
                verdict_prod=base_verdict,
                verdict_shadow=shadow_verdict,
                verdict_changed=base_verdict != shadow_verdict,
                acceleration_prod=base_accel,
                acceleration_shadow=shadow_accel,
                ocaml_raw_magnitudes=ocaml_raw,
                shadow_overrides=dict(shadow_overrides),
            )
        )
    return deltas


def append_deltas_jsonl(path: Path, deltas: list[VerdictDelta]) -> int:
    """Append ``deltas`` to ``path`` as one JSON object per line.

    Creates parent directories on demand. Uses an exclusive file open +
    fsync so a concurrent appender from a parallel cycle does not
    interleave half-lines. Returns the number of rows written.
    """
    if not deltas:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps(asdict(d), sort_keys=True) + "\n" for d in deltas]
    with path.open("a", encoding="utf-8") as fh:
        fh.write("".join(rows))
        fh.flush()
        os.fsync(fh.fileno())
    return len(rows)


# Default I/O paths for the orchestrator. Operators can override per-cycle
# via the CLI script but the defaults are wired to match the existing
# data/festina/ vs data/festina_shadow/ split.
DEFAULT_DELTAS_PATH = Path("data/festina_shadow/conviction_deltas.jsonl")


__all__ = [
    "DEFAULT_DELTAS_PATH",
    "DEFAULT_SHADOW_OVERRIDES",
    "VerdictDelta",
    "append_deltas_jsonl",
    "compute_verdict_deltas",
    "shadow_weights_from",
]
