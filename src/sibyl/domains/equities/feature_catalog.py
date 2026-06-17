"""Computable-feature catalog oracle for equities tournament challengers.

A feature is "computable" for an equities challenger iff it is a NAMED extractor
column (not a formula-DSL expression, not a FeatureStore entry — that registry is
disjoint from the trainer's assembled matrix). The authoritative set has no single
enumeration, so it is the UNION of the extractor's declared names and the parent
model's trained ``feature_names.json`` (which carries the ``gkx_*``/composite names
the extractor literal omits). Used to ground the synthesizer prompt, validate
hypotheses at emission, and seed the deterministic proposer. Pure + deterministic;
the expensive extractor instantiation is memoized (the small parent
``feature_names.json`` is re-read per call — negligible). No data fetch (verified
2026-06-16: ``extractor.feature_names()`` is ~0.16s, ~325 names; v7 = 97; union =
351; under-used = 254).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

_DEFAULT_PARENT = "models/equities_v7"


def parent_features(parent_model_dir: str = _DEFAULT_PARENT) -> list[str]:
    """The parent model's trained feature names (``feature_subset``-eligible)."""
    path = Path(parent_model_dir) / "feature_names.json"
    return list(json.loads(path.read_text()))


@lru_cache(maxsize=8)
def _extractor_names() -> tuple[str, ...]:
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    return tuple(EquitiesFeatureExtractor().feature_names())


def equities_feature_catalog(parent_model_dir: str = _DEFAULT_PARENT) -> set[str]:
    """The computable universe: extractor names UNION the parent's trained names."""
    return set(_extractor_names()) | set(parent_features(parent_model_dir))


def under_used_features(parent_model_dir: str = _DEFAULT_PARENT) -> list[str]:
    """Extractor columns the parent did NOT train on (``feature_additions``-eligible).

    Deterministically ordered so the proposer's sweep is reproducible.
    """
    parent = set(parent_features(parent_model_dir))
    return sorted(f for f in _extractor_names() if f not in parent)


def equities_formula_vocabulary(parent_model_dir: str = _DEFAULT_PARENT) -> set[str]:
    """Columns a pointwise formula feature (approach C-A) may reference.

    The catalog (extractor ∪ parent) MINUS the names that are NOT computed
    identically by both the train and the single-ticker score builders:
    - ``sr_*`` (sector-relative) — absent on the single-ticker score path.
    - ``gkx_*`` — the gkx block consumes the price history it is *handed*, and the
      trainer loads FULL history while ValueScorer loads a bounded window, so a
      window-dependent gkx feature can differ train-vs-score (heavy-review finding,
      2026-06-17). Excluded from C-A's pointwise vocabulary; gkx-referencing
      formulas need the Phase-B window-equivalence work first.
    - ``fwd_return``/``target`` — the label, never an input.
    A formula whose identifiers all live here computes identically at train and
    score, preserving the present-at-train/NaN-at-serve invariant.
    """
    excluded = {"fwd_return", "target"}
    return {
        f
        for f in equities_feature_catalog(parent_model_dir)
        if not f.startswith("sr_") and not f.startswith("gkx_") and f not in excluded
    }
