"""Optional downstream-tournament check for the explain prompt's proposed_features.

The explain reward's inner loop is an LLM-judge (qualitative). This module adds a
*promotion-time, quantitative* validation: take the winning prompt's
``proposed_features``, materialize them via ``autopilot.hypothesis_materializer``,
and score the registered candidates with a tournament round. It is a building
block — wired by the operator at promotion time, never an inner-loop gate (it is
slow + needs the feature store + a tournament + historical data).

**Honest prerequisite:** ``hypothesis_materializer.materialize`` only *registers +
scores* feature entries that carry a **DSL formula**; bare-name / prose entries
pass through unscored. The current explain ``PROMPT_TEMPLATE`` emits
``"feature_name: justification"`` prose, so this check yields a quantitative IC
only once the prompt is tuned to emit ``{"name": ..., "formula": ...}`` entries.
Until then it reports ``n_materialized=0`` honestly rather than a fake number.

Both ``materialize_fn`` and ``tournament_fn`` are injected (no defaults) so the
orchestration is unit-tested without PG / feature store / tournament, and so the
operator wires the real, data-bound implementations explicitly.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sibyl.optim.rewards.explain_prompt import ExplainEvalRecord, _run_explain, prompts_from_value

logger = logging.getLogger(__name__)

# materialize_fn(feature_additions) -> object with .registered (list[str]) + .skipped.
MaterializeFn = Callable[[list[Any]], Any]
# tournament_fn(feature_name) -> walk-forward IC for a challenger using that feature.
TournamentFn = Callable[[str], float | None]
# llm_fn(prompt) -> raw text (reuses the explain reward's standalone replay).
LlmFn = Callable[[str], str]


@dataclass(frozen=True)
class DownstreamReport:
    """Outcome of the downstream materialize → tournament check."""

    n_proposed: int
    n_registered: int
    feature_ics: dict[str, float] = field(default_factory=dict)
    skipped: list[tuple[str, str]] = field(default_factory=list)

    @property
    def mean_ic(self) -> float | None:
        vals = [v for v in self.feature_ics.values() if v is not None]
        return sum(vals) / len(vals) if vals else None

    @property
    def max_ic(self) -> float | None:
        vals = [v for v in self.feature_ics.values() if v is not None]
        return max(vals) if vals else None


def extract_proposed_features(
    value: dict[str, str],
    records: Sequence[ExplainEvalRecord],
    *,
    llm_fn: LlmFn,
    max_records: int = 25,
) -> list[Any]:
    """Replay the (winning) explain prompt over ``records`` and collect proposed_features.

    Returns the de-duplicated union of every analysis's ``proposed_features`` list
    (each item passes straight to ``materialize`` — a string or a {name, formula}
    dict).
    """
    template = prompts_from_value(value)
    seen: set[str] = set()
    out: list[Any] = []
    for record in list(records)[:max_records]:
        analysis = _run_explain(template, record, llm_fn)
        if not analysis:
            continue
        for feat in analysis.get("proposed_features") or []:
            key = feat if isinstance(feat, str) else str(feat)
            if key not in seen:
                seen.add(key)
                out.append(feat)
    return out


def downstream_feature_check(
    proposed_features: list[Any],
    *,
    materialize_fn: MaterializeFn,
    tournament_fn: TournamentFn,
) -> DownstreamReport:
    """Materialize ``proposed_features`` then tournament-score each registered one.

    ``materialize_fn`` should wrap ``hypothesis_materializer.materialize`` (bound to
    a domain + historical_df + feature store); ``tournament_fn`` should run a
    walk-forward IC round for a challenger using the named feature. Pure
    orchestration — never raises on a single feature's failure.
    """
    if not proposed_features:
        return DownstreamReport(n_proposed=0, n_registered=0)

    result = materialize_fn(proposed_features)
    registered = list(getattr(result, "registered", []) or [])
    skipped = list(getattr(result, "skipped", []) or [])

    feature_ics: dict[str, float] = {}
    for name in registered:
        try:
            ic = tournament_fn(name)
        except Exception as exc:  # noqa: BLE001 — one feature's failure must not abort
            logger.warning("downstream check: tournament_fn raised for %s: %s", name, exc)
            continue
        if ic is not None:
            feature_ics[name] = float(ic)

    return DownstreamReport(
        n_proposed=len(proposed_features),
        n_registered=len(registered),
        feature_ics=feature_ics,
        skipped=skipped,
    )


__all__ = ["DownstreamReport", "downstream_feature_check", "extract_proposed_features"]
