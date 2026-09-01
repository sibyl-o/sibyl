"""Cheap abbreviated trainer for tournament challengers with ``feature_additions``.

A tournament :class:`~sibyl.research.tournament.ChallengerSpec` can propose
``feature_additions`` — features BEYOND the parent model's set. Score-time
ablation (``ValueScorer.predict_features(allowed_features=...)``) can only
RESTRICT to features the parent model already knows, so an additions challenger
has no trained model and scores identically to its parent — the byte-identical
IC the flywheel audit (#3) and the 2026-06-10 re-audit flagged. This module
trains a real, cheap LightGBM variant on the parent's features PLUS the
additions and writes it to ``models/<challenger>/`` so the tournament can score
it as a genuinely different model.

**"Cheap" is deliberate.** Small ``n_estimators``, no Boruta / PBO / multi-horizon.
The goal is a *differentiated* cross-sectional ranking signal for tournament
comparison, NOT a production model. A challenger that wins the tournament still
passes the full ADR-005 promotion gate (which retrains + validates properly) and
operator sign-off before any live capital — this never auto-promotes.

Design / scope (this is the keystone's first slice):

* :func:`build_challenger_trainer_config` — PURE config assembly (the slice that
  ships here): reads the parent ``feature_names.json``, builds the allowlist
  ``parent ∪ additions``, writes it next to the output, and returns an
  abbreviated, v7-faithful (LambdaRank / 252d / v8-levers-off) config. No data
  access — fully unit-testable.
* :func:`train_challenger_model` — thin wrapper: build the config, run
  :class:`EquitiesModelTrainer`. Data-dependent (needs the equities store), so it
  is exercised by integration/operator runs, not the unit suite.

Deferred follow-ups (documented, not in this slice):

1. **Train-on-demand wiring** in ``scripts/tournament_round.py``: when a
   challenger has ``feature_additions`` and no ``models/<challenger>/`` yet,
   call :func:`train_challenger_model` before its first round. (Today the round
   runner only scores; it never trains.)
2. **Addition materializability**: the trainer's feature allowlist only KEEPS
   columns the extractor actually produces, so an addition the
   :class:`EquitiesFeatureExtractor` does not emit is silently dropped — the
   model then equals the parent again. Each new addition must be a named feature
   the extractor can compute (often via a fetcher + signal dict). A guard that
   warns when an addition isn't in the assembled matrix belongs with that work.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.equities.trainer import EquitiesTrainerConfig
    from sibyl.models.registry import ModelRegistry

logger = logging.getLogger(__name__)

# Cheap-but-differentiating: enough rounds to learn the additions' contribution,
# none of the expensive validation (that is the promotion gate's job, not the
# tournament's). Overridable via build_challenger_trainer_config(n_estimators=).
_CHALLENGER_N_ESTIMATORS = 60
# The trainer rejects an allowlist that keeps fewer than this many features
# (trainer.py), so the parent ∪ additions union must clear it.
_MIN_ALLOWLIST = 10


def _read_parent_features(parent_model_dir: str | Path) -> list[str]:
    """The parent model's ordered ``feature_names.json`` list."""
    path = Path(parent_model_dir) / "feature_names.json"
    if not path.exists():
        raise FileNotFoundError(f"parent model has no feature_names.json: {path}")
    names = json.loads(path.read_text())
    if not isinstance(names, list) or not names:
        raise ValueError(f"parent feature_names.json is empty/invalid: {path}")
    return [str(n) for n in names]


def challenger_feature_allowlist(
    parent_features: list[str], feature_additions: list[str]
) -> list[str]:
    """``parent ∪ additions`` preserving parent order then new additions, de-duped.

    An addition already in the parent set is not duplicated (so a spec that names
    an existing feature as an "addition" is a no-op, not an error).
    """
    additions = [str(f).strip() for f in (feature_additions or []) if str(f).strip()]
    seen: set[str] = set()
    allow: list[str] = []
    for f in [*parent_features, *additions]:
        if f not in seen:
            seen.add(f)
            allow.append(f)
    return allow


def build_challenger_trainer_config(
    *,
    parent_model_dir: str | Path,
    feature_additions: list[str],
    output_dir: str | Path,
    data_dir: str = "data/equities",
    n_estimators: int = _CHALLENGER_N_ESTIMATORS,
    formula_features: list[dict[str, str]] | None = None,
    **overrides: Any,
) -> EquitiesTrainerConfig:
    """Assemble an abbreviated, v7-faithful trainer config for a challenger.

    The allowlist is ``parent ∪ feature_additions`` written to
    ``<output_dir>/feature_allowlist.txt`` (the trainer reads a file). Cheap
    knobs (small ``n_estimators``, no Boruta / PBO / multi-horizon) keep it fast;
    the LambdaRank / 252d shape mirrors v7 so the round IC is comparable, and the
    v8 alpha levers stay OFF (the 2026-05 "degrade vs v7" result was on the
    per-ticker-phase basis ADR-028 invalidated; OFF is a pending-retest policy, not
    a supported conclusion — see CLAUDE.md).
    Pure assembly: writes the allowlist file but does NOT train.
    """
    from sibyl.domains.equities.trainer import EquitiesTrainerConfig

    parent = _read_parent_features(parent_model_dir)
    # Formula-feature names (approach C-A) join the allowlist so the trainer keeps
    # the derived column; the (name, formula) pairs become cfg.derived_formulas so
    # build_feature_row computes them.
    _formulas = formula_features or []
    formula_names = [str(f["name"]) for f in _formulas if f.get("name")]
    derived = [
        (str(f["name"]), str(f["formula"])) for f in _formulas if f.get("name") and f.get("formula")
    ] or None
    allow = challenger_feature_allowlist(parent, [*feature_additions, *formula_names])
    if len(allow) < _MIN_ALLOWLIST:
        raise ValueError(
            f"challenger allowlist too small ({len(allow)} features); the trainer "
            f"requires >= {_MIN_ALLOWLIST} (parent had {len(parent)})"
        )
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    allow_file = out / "feature_allowlist.txt"
    allow_file.write_text("\n".join(allow) + "\n")

    cfg = EquitiesTrainerConfig(
        data_dir=str(data_dir),
        output_dir=str(out),
        feature_allowlist_file=str(allow_file),
        mode="cross_sectional",
        model_type="lambdarank",  # match v7
        target_horizon_days=252,  # match v7
        n_estimators=n_estimators,  # cheap
        use_boruta=False,  # cheap: skip the expensive feature selection
        compute_pbo=False,  # cheap: skip the overfitting probe
        multi_horizon=False,  # cheap: single horizon
        # v8 levers OFF — they degrade vs v7 (CLAUDE.md equities version policy).
        residualize_target=False,
        rank_normalize=False,
        use_meta_features=False,
        derived_formulas=derived,
        **overrides,
    )
    return cfg


def train_challenger_model(
    *,
    spec: Any,
    parent_model_dir: str | Path,
    output_dir: str | Path,
    data_dir: str = "data/equities",
    n_estimators: int = _CHALLENGER_N_ESTIMATORS,
    data_end_date: str | None = None,
) -> dict[str, Any]:
    """Train a cheap challenger variant and write it to ``output_dir``.

    ``spec`` is a :class:`~sibyl.research.tournament.ChallengerSpec`; only its
    ``name`` and ``feature_additions`` are used. Returns the trainer's metrics
    dict. Data-dependent — the equities store must be present — so the tournament
    round runner (train-on-demand, deferred) and operator runs call this, not the
    unit suite.
    """
    from sibyl.domains.equities.feature_catalog import assert_computable_additions
    from sibyl.domains.equities.trainer import EquitiesModelTrainer

    additions = list(getattr(spec, "feature_additions", []) or [])
    formula_features = list(getattr(spec, "formula_features", []) or [])
    if not additions and not formula_features:
        raise ValueError(
            "train_challenger_model is only for challengers with feature_additions or "
            "formula_features; feature_subset challengers are handled by score-time ablation"
        )
    # E1 (materialization gate): reject a non-computable feature_addition BEFORE the
    # expensive train (~0.16s catalog lookup vs ~10 min). A fiction otherwise trains,
    # gets silently dropped from the model's feature set, and the challenger scores as a
    # degenerate parent-clone — caught only downstream by the E2 clone-guard, after the
    # waste. Fails fast + names the offender. Callers (tournament round, gate_eval, T3)
    # already handle a train error gracefully (parent-baseline / dropped fold / held).
    assert_computable_additions(additions, str(parent_model_dir))
    cfg = build_challenger_trainer_config(
        parent_model_dir=parent_model_dir,
        feature_additions=additions,
        output_dir=output_dir,
        data_dir=data_dir,
        n_estimators=n_estimators,
        formula_features=formula_features,
        data_end_date=data_end_date,  # leakage embargo → EquitiesTrainerConfig via **overrides
    )
    logger.info(
        "training challenger %s: parent=%s + %d additions + %d formulas, n_estimators=%d",
        getattr(spec, "name", "?"),
        parent_model_dir,
        len(additions),
        len(formula_features),
        cfg.n_estimators,
    )
    return EquitiesModelTrainer(config=cfg).train()


# ── P0.5: lazy challenger registration (ADR-021 Phase-2 PR-A) ───────────────
#
# ``train_challenger_model`` writes ``models/<challenger>/`` but never registers
# the challenger, so a ``model_performance_series`` row keyed on its model_id had
# no ``model_registry`` row behind it (and the alpha_event_ledger FK
# ``model_id REFERENCES model_registry(model_id)`` would reject it). Registering at
# TRAIN time would mint a registry row for every ephemeral tournament trial; the
# panel-decided fix is to register LAZILY at the PERSIST path — only a challenger
# that is actually being folded into the unified quality series gets a row, and the
# get-or-create is idempotent on (challenger_name, config_hash) so a re-persist
# never duplicates.


def challenger_model_id(challenger_name: str) -> str:
    """Stable registry slug for an equities tournament challenger.

    Deterministic + idempotent: the same ``challenger_name`` always maps to the
    same ``model_id`` (so a re-persist resolves the existing registry row, never a
    new one). Lowercased, non-alphanumerics collapsed to ``_``.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", str(challenger_name).strip().lower()).strip("_")
    if not slug:
        raise ValueError(f"challenger_name produced an empty slug: {challenger_name!r}")
    return f"equities_challenger_{slug}"


def challenger_config_hash(model_dir: str | Path) -> str:
    """Deterministic config hash for a trained challenger from its feature set.

    The feature allowlist (``parent ∪ additions``) is what makes one challenger
    config distinct from another, so hashing it yields a stable id that changes
    EXACTLY when the feature set changes — which is precisely when the registry
    ``version`` should bump (``register_challenger``). Prefers
    ``feature_allowlist.txt`` (what the challenger was trained on), falls back to
    ``feature_names.json``. Raises if neither exists — a challenger with no
    defining feature artifact has no config to hash, and silently inventing one
    would defeat the version-bump-on-config-change contract.
    """
    d = Path(model_dir)
    allow = d / "feature_allowlist.txt"
    names = d / "feature_names.json"
    if allow.exists():
        payload = allow.read_text(encoding="utf-8")
    elif names.exists():
        # Normalize JSON to its sorted name list so ordering/whitespace don't
        # perturb the hash.
        loaded = json.loads(names.read_text(encoding="utf-8"))
        payload = "\n".join(sorted(str(n) for n in loaded))
    else:
        raise FileNotFoundError(
            f"challenger {model_dir} has neither feature_allowlist.txt nor "
            f"feature_names.json — no config to hash"
        )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def register_challenger(
    *,
    challenger_name: str,
    config_hash: str,
    model_dir: str | Path,
    metrics: dict[str, Any] | None = None,
    n_features: int | None = None,
    registry: ModelRegistry | None = None,
) -> tuple[str, int]:
    """Idempotent get-or-create of an ``experimental`` registry entry for a challenger.

    Returns ``(model_id, version)`` — what a ``model_performance_series`` row keys
    on. The model is registered as ``status='experimental'``, ``domain='equities'``,
    ``path=model_dir``. Lifecycle is ``experimental → candidate → promoted /
    archived``; a TTL-archive sweep of long-unscored experimental challengers is a
    tracked follow-up (deliberately NOT built here).

    Version policy — monotonic per CONFIG change (panel spec):

    * No existing entry → ``version = 1``.
    * Existing entry, SAME ``config_hash`` → returned UNCHANGED: same model_id +
      same version (no bump, no duplicate row — the registry PK is model_id). The
      passed ``metrics`` are merged onto the existing ones (latest IC refreshed),
      and the lifecycle ``status`` is PRESERVED (a challenger already promoted to
      ``candidate`` is not silently reset).
    * Existing entry, DIFFERENT ``config_hash`` → ``version += 1`` (the config
      genuinely changed → a different model → new series rows under the new
      version) and the soak restarts at ``status='experimental'``.

    ``config_hash`` is stored in ``metrics['config_hash']`` so the next call can
    detect a config change. Idempotent on (challenger_name, config_hash) end to end.
    """
    from sibyl.models.registry import ModelEntry
    from sibyl.models.registry import ModelRegistry as _Registry

    reg = registry if registry is not None else _Registry()
    model_id = challenger_model_id(challenger_name)
    existing = reg.get(model_id)
    now = datetime.now(UTC).isoformat()

    new_metrics: dict[str, Any] = dict(metrics or {})
    new_metrics["config_hash"] = config_hash
    new_metrics["challenger_name"] = str(challenger_name)

    if existing is None:
        version = 1
        trained_at = now
        status = "experimental"
        merged_metrics = new_metrics
    elif (existing.metrics or {}).get("config_hash") == config_hash:
        # Same config → same identity. Idempotent: keep version + lifecycle status,
        # refresh metrics in place (merge, don't clobber unrelated keys).
        version = int(existing.version)
        trained_at = existing.trained_at or now
        status = existing.status
        merged_metrics = {**(existing.metrics or {}), **new_metrics}
    else:
        # Config changed → a genuinely different model. Bump version, restart soak.
        version = int(existing.version) + 1
        trained_at = now
        status = "experimental"
        merged_metrics = {**(existing.metrics or {}), **new_metrics}

    if n_features is None:
        n_features = _challenger_n_features(model_dir)

    entry = ModelEntry(
        model_id=model_id,
        domain="equities",
        version=version,
        path=str(model_dir),
        status=status,
        trained_at=trained_at,
        registered_at=now,
        n_features=n_features,
        metrics=merged_metrics,
        description=(
            f"equities tournament challenger {challenger_name!r} (ADR-021 PR-A lazy registration)"
        ),
        tags=["equities_challenger"],
    )
    reg.register(entry)
    logger.info(
        "registered equities challenger %s v%d (config_hash=%s, status=%s)",
        model_id,
        version,
        config_hash,
        status,
    )
    return model_id, version


def _challenger_n_features(model_dir: str | Path) -> int:
    """Best-effort feature count from the challenger's artifacts (0 if unknown)."""
    d = Path(model_dir)
    for fname in ("feature_allowlist.txt", "feature_names.json"):
        path = d / fname
        if not path.exists():
            continue
        try:
            if fname.endswith(".json"):
                return len(json.loads(path.read_text(encoding="utf-8")))
            return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
        except Exception:  # pragma: no cover - artifact read guard
            return 0
    return 0
