"""Walk-forward retraining autopilot.

Per-domain weekly cadence:

  1. ``run_once(domain, ...)`` — train candidate, run head-to-head walk-
     forward backtest vs current production, apply ``promotion_gate``,
     register decision in the model registry + audit trail.

  2. ``canary_check(domain, ...)`` — daily/separate tick. If a model has
     held ``shadow_production`` status for >= ``min_shadow_weeks`` AND
     wins on the configured ``canary_metric`` for each of those weeks
     (rolling attribution proxy), promote shadow → production.

Constraints (see CLAUDE.md):
  * No edits to ``supervisor/retrainer.py`` or ``supervisor/watcher.py``.
  * Imports ``_TRAIN_COMMANDS`` from supervisor.retrainer to stay in
    sync with the existing dispatcher.
  * All file writes are atomic (``.tmp`` + ``os.replace``).
  * Audit trail is append-only ``data/audit_trail.jsonl``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

# Reuse the existing trainer dispatcher so the autopilot stays in sync
# with whatever the supervisor invokes for refits. If the import fails
# (e.g. retrainer module structure changes), we fall back to a local
# copy with a logged warning so the autopilot keeps working.
try:
    from sibyl.supervisor.retrainer import _TRAIN_COMMANDS  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001 — defensive
    # Fallback duplicate. KEEP IN SYNC with src/sibyl/supervisor/retrainer.py
    _TRAIN_COMMANDS: dict[str, list[str]] = {  # type: ignore[no-redef]
        "crypto": ["uv", "run", "sibyl", "train", "crypto", "--consensus"],
        "nfl": ["uv", "run", "sibyl", "train", "nfl"],
        "nhl": ["uv", "run", "sibyl", "train", "nhl"],
        "mlb": ["uv", "run", "sibyl", "train", "mlb"],
        "weather": ["uv", "run", "sibyl", "train", "weather"],
        "equities": ["uv", "run", "sibyl", "train", "equities"],
        "economics": ["uv", "run", "sibyl", "train", "economics", "--bayesian"],
    }

from sibyl.autopilot.overfitting_gate import (
    PBO_VERDICT_KEY,
    PBO_VERDICT_REASON_KEY,
    pbo_verdict_reason,
)
from sibyl.autopilot.promotion_gate import PromotionDecision, decide
from sibyl.domains.crypto.offline_gate import evaluate_crypto_offline_gate

if TYPE_CHECKING:
    from sibyl.models.registry import ModelEntry, ModelRegistry


# ---------------------------------------------------------------------------
# Phase-2 offline directional-skill gate (fail-closed pre-check)
# ---------------------------------------------------------------------------
#
# Crypto-only (v1). Runs the leakage-safe OOS directional-Brier gate on the
# candidate's own artifact BEFORE it can earn shadow_production. A non-admit
# verdict (or ANY exception from the gate itself) flips ``decision.promote``
# to False in place — this is an ADDITIONAL upstream floor; the stage-2 live
# RPS paired gate remains the downstream final arbiter.
_OFFLINE_GATED_DOMAINS = frozenset({"crypto"})


def _apply_offline_gate(domain: str, cand_entry: Any, decision: PromotionDecision) -> None:
    """Fail-closed Phase-2 offline directional-skill pre-check.

    Only for crypto. If ``decide()`` already rejected, do nothing — never
    resurrect a rejected decision. Otherwise run the leakage-safe OOS
    directional-Brier gate on the candidate's own artifact; a non-admit
    verdict (or ANY exception) flips ``decision.promote`` to False in place
    and appends the reason. The stage-2 live RPS gate remains downstream.
    """
    if domain not in _OFFLINE_GATED_DOMAINS or not decision.promote:
        return
    try:
        verdict = evaluate_crypto_offline_gate(cand_entry.path)
    except Exception as exc:  # noqa: BLE001 — fail-closed
        logger.warning(
            "offline_gate errored for %s — BLOCK: %r", getattr(cand_entry, "path", "?"), exc
        )
        decision.promote = False
        decision.reason = f"{decision.reason} | offline_gate_error:{exc}"
        return
    if not verdict.admitted:
        logger.warning(
            "offline_gate BLOCK candidate=%s: %s (mean_delta=%s ci_low=%s)",
            getattr(cand_entry, "path", "?"),
            verdict.reason,
            verdict.mean_delta_brier,
            verdict.ci_low,
        )
        decision.promote = False
        decision.reason = f"{decision.reason} | {verdict.reason}"


def _apply_pbo_verdict_gate(
    domain: str, cand_metrics: dict[str, Any], decision: PromotionDecision
) -> None:
    """Fail-closed consumer for the TRAINER-side PBO verdict.

    ``sibyl.domains.equities.trainer.evaluate_pbo_gate`` already decides, at
    train time and fail-closed, whether a candidate's CPCV PBO certifies it —
    and stamps ``pbo_gate_passed`` / ``pbo_gate_reason`` into the artifact.
    Nothing consumed that verdict, so the "hard requirement" blocked exactly
    nothing. This is the consumer.

    Semantics (only for :data:`_PBO_VERDICT_REQUIRED_DOMAINS`):

    * verdict FALSE → block, quoting the trainer's reason;
    * verdict ABSENT or unreadable → block. Absence of evidence is not
      evidence of absence: the autopilot asks its trainer for the statistic
      (``_EXTRA_TRAIN_FLAGS``), so a missing verdict means the measurement did
      not happen, which is precisely the case that must not promote.
    * verdict TRUE → no-op.

    Never resurrects an already-rejected decision (mirrors
    :func:`_apply_offline_gate`): it can only ever flip ``promote`` to False.
    """
    if domain not in _PBO_VERDICT_REQUIRED_DOMAINS or not decision.promote:
        return
    blocked = pbo_verdict_reason(cast("dict[str, object]", cand_metrics), require=True)
    if blocked is None:
        return
    logger.warning("pbo_verdict_gate BLOCK %s candidate: %s", domain, blocked)
    decision.promote = False
    decision.reason = f"{decision.reason} | REJECT (overfitting, fail-closed): {blocked}"


# ---------------------------------------------------------------------------
# MLflow tracking hook (optional)
# ---------------------------------------------------------------------------
#
# Tracking failures must never block a retrain. We wrap the call in
# try/except, and the hook itself is also defensive (returns "" on
# missing mlflow / any exception). The double-guard is deliberate.
_MLFLOW_DECISION_MAP = {
    "promoted_to_shadow": ("promoted_to_shadow", "shadow_production"),
    "no_production": ("promoted_to_production", "production"),
    "rejected": ("rejected", None),
    "train_failed": ("rejected", None),
    "no_candidate": ("rejected", None),
}


def _log_mlflow(
    outcome: RetrainOutcome,
    cand_entry: ModelEntry | None,
    prod_entry: ModelEntry | None,
) -> None:
    """Fire-and-forget MLflow hook; swallows all errors."""
    try:
        from sibyl.tracking import log_walkforward_run

        decision_tag, promoted_to = _MLFLOW_DECISION_MAP.get(
            outcome.decision, (outcome.decision, None)
        )
        candidate_payload: dict[str, Any] = {
            "model_id": outcome.candidate_model_id or "",
            "metrics": dict(outcome.cand_metrics),
        }
        if cand_entry is not None:
            candidate_payload["config"] = {
                "model_id": cand_entry.model_id,
                "n_features": getattr(cand_entry, "n_features", None),
                "version": getattr(cand_entry, "version", None),
            }
        production_payload: dict[str, Any] = {
            "model_id": outcome.production_model_id or "",
            "metrics": dict(outcome.prod_metrics),
        }
        if prod_entry is not None:
            production_payload["config"] = {
                "model_id": prod_entry.model_id,
                "n_features": getattr(prod_entry, "n_features", None),
                "version": getattr(prod_entry, "version", None),
            }
        log_walkforward_run(
            domain=outcome.domain,
            candidate=candidate_payload,
            production=production_payload,
            decision=decision_tag,
            promoted_to=promoted_to,
        )
    except Exception:  # noqa: BLE001 — tracking is never load-bearing
        logger.debug("MLflow hook failed for %s; continuing", outcome.domain, exc_info=True)


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


_VALID_DOMAINS: tuple[str, ...] = (
    "nfl",
    "crypto",
    "economics",
    "mlb",
    "nhl",
    "weather",
    "equities",
)
_VALID_CANARY_METRICS: tuple[str, ...] = ("ic", "sharpe", "hit_rate")
_DEFAULT_AUDIT_PATH = "data/audit_trail.jsonl"
# Test isolation for the audit trail (#2328). When set, this path overrides BOTH the
# default above and configs/autopilot.toml's `audit_path`, in this process and in
# every child it spawns, since children inherit the environment. tests/conftest.py
# points it at a session tmp dir, so a real `sibyl autopilot canary` child writes
# there, not into the checkout's trail.
#
# The CONTRACT: it overrides DEFAULTS only. An explicit `audit_path=` argument is
# honoured as given, so a caller that names the checkout's trail still writes it (the
# in-process test guard refuses that, and #2332's filesystem tripwire is the backstop).
# A child spawned with a scrubbed environment (`env={}`) does not inherit it either.
#
# Production does not set it. On gmk (2026-09-25 ~16:58Z) no SIBYL_AUTOPILOT* name was
# in /etc/sibyl/env or the user systemd environment, and no unit file mentions it.
# Whenever it is in force it is logged at WARNING, so a stray setting can never
# redirect the trail silently.
_AUDIT_PATH_ENV = "SIBYL_AUTOPILOT_AUDIT_PATH"


def _audit_path_override() -> str | None:
    """The override's path when set, logged at WARNING by name and path; else None."""
    path = os.environ.get(_AUDIT_PATH_ENV)
    if not path:
        return None
    logger.warning(
        "autopilot audit trail redirected: %s=%s (test isolation, #2328)", _AUDIT_PATH_ENV, path
    )
    return path


def _default_audit_path() -> str:
    return _audit_path_override() or _DEFAULT_AUDIT_PATH


# ADR-021 P0c (DSR fail-closed). Per-gate FLOOR for the number of trials the
# equities winner is selected from.
#
# 2026-08-01: raised 1 -> 2. This is a DOCUMENTED CONSERVATIVE FLOOR, not an
# estimate of the true search breadth — that number is not recorded anywhere
# this gate can read, and inventing one would silently mis-deflate every
# equities Sharpe. What the floor asserts is only what is provable:
#
#   ``run_once`` itself is a max-of-2 selection. It backtests production AND
#   the candidate, promotes whichever wins the canary comparison, and reports
#   the WINNER's Sharpe to this gate. Best-of-2 is therefore the minimum
#   selection demonstrably happening, and 1 (= "no selection at all") was
#   simply false.
#
# Why not a bigger, more "realistic" number: the real breadth is larger but
# UNATTRIBUTABLE per candidate. The repo can only bound it loosely --
# ``scripts/research_equities_hparam_sweep.py`` searches a 64-point grid
# (default ``--max-trials 8``); the CLAUDE.md-mandated v8 lever protocol is 3
# one-at-a-time ablations; ``research.tournament.MAX_ACTIVE_CHALLENGERS`` caps
# the equities challenger roster at 10; 20 equities model dirs exist in-tree.
# None of those is stamped on the artifact that arrives here, so picking one
# would be a guess wearing a citation.
#
# Consequence, stated explicitly because it is a real behaviour change:
# n_trials > 1 (a) raises the DSR's benchmark Sharpe ``sr_zero`` from 0.0 to
# ~1.088, so a candidate must now clear roughly that Sharpe rather than merely
# beat zero, and (b) ARMS the PBO branch of ``check_overfitting``, which only
# hard-gates at ``n_trials > 1`` — that arming is the point of the change.
#
# This stays ONLY the floor: Task #35 threads the research tournament's
# monotonic ``cumulative_trials`` over the top at the gate call site
# (``_tighten_n_trials_with_cumulative``), a pure tightening, never a loosening.
#
# HELD AT 1 (2026-08-01, expert panel on PR #1635). The units fix below — pairing
# a PER-PERIOD Sharpe with a per-period observation count — and this tightening
# are BOTH correct, but they are different KINDS of change, and landing them
# atomically as a hard gate conflates them:
#
#   * the units fix corrects a WRONG NUMBER (an annualized Sharpe paired with a
#     per-period n inflated it by sqrt(365.25/63) = 2.4078);
#   * this constant tightens a POLICY (how much selection breadth to deflate for).
#
# Together they move the repo's own fixture Sharpe of 1.3 annualized from
# DSR 0.9513 (PASS) to 0.1876 (REJECT) — i.e. they freeze equities
# auto-promotion — and at n_observations ~ 4 nothing could distinguish "correctly
# rejected" from "rejected because the gate is starved". Shipping the arithmetic
# correction while HOLDING the policy buys one full retrain cycle of honest
# telemetry (`sharpe_per_period`, `pbo_n_splits`, the starvation WARNING) before
# anything is armed on it.
#
# At 1 the DSR branch is advisory — but the PBO fail-closed gate DOES still bite,
# so insufficient evidence continues to block. Raise this to >= 2 once EITHER
# `n_observations` is informative (>= 20 — a finer rebalance or a longer window)
# OR `deflated_sharpe_ratio` gains Bailey-LdP's cross-trial DISPERSION term,
# without which `sr_zero` does not scale with observation frequency and the
# obvious starvation fix (score daily returns) perversely makes the gate HARDER.
_EQUITIES_DSR_N_TRIALS = 1

# ADR-021 P0c follow-up (crypto under the DSR gate). The crypto generic
# walk-forward (WalkForwardLiveBacktester) likewise evaluates a single
# candidate head-to-head against production at gate time — no
# hyperparameter sweep happens here — so n_trials == 1 (the honest
# scalar, mirroring equities). NOTE: the selection bias from crypto's
# on-freshness model flood (3-4 experimental models/day, evaluate_newest
# picks the newest) is a SEQUENTIAL, over-time multiple-testing exposure,
# NOT a pick-best-of-N at a single gate; each gate genuinely tests one
# candidate. Task #35 now corrects for that sequential exposure: the
# research tournament's monotonic ``cumulative_trials`` is threaded over
# this per-gate floor at the gate call site
# (``_tighten_n_trials_with_cumulative``), so n_trials reflects every
# challenger ever evaluated for the domain (previously this was deemed
# out of scope). With n_trials == 1 (no cumulative count available) the
# DSR still reduces to the Probabilistic Sharpe Ratio (deflate the Sharpe
# by its observation count) — a Sharpe that cannot clear PSR >=
# dsr_threshold is no longer rubber-stamped.
_CRYPTO_DSR_N_TRIALS = 1

# Domains whose walk-forward emits DSR inputs (sharpe + n_observations +
# n_trials) and must therefore FAIL CLOSED when those inputs are absent
# at gate time. Equities is the audited path; crypto is the ADR-021 P0c
# follow-up — its generic backtester now emits n_observations (= the
# daily-return observation count behind the Sharpe) + n_trials (= 1)
# alongside the Sharpe, so the gate can deflate it instead of certifying
# an unvalidated Sharpe. Sports domains don't emit a Sharpe (gated on
# ic/hit_rate) so they keep the backwards-compatible skip-on-missing.
_DSR_FAILCLOSED_DOMAINS: frozenset[str] = frozenset({"equities", "crypto"})

# Domains whose candidate MUST carry the trainer-side PBO verdict
# (``pbo_gate_passed``) for a promotion to be allowed. Equities only, and the
# membership is COUPLED to ``_resolve_train_command`` adding ``--pbo`` for the
# same domain: the autopilot may only fail-closed on a statistic it actually
# asked the trainer to compute. Adding a domain here without also making its
# training path emit a verdict blocks every candidate in that domain.
#
# Crypto is deliberately absent: its trainer writes ``pbo``/``pbo_n_splits``
# but no verdict, so requiring one there would reject every crypto candidate.
_PBO_VERDICT_REQUIRED_DOMAINS: frozenset[str] = frozenset({"equities"})


_VALID_LIVE_GATE_MODES: tuple[str, ...] = ("advisory", "mandatory")


def _parse_train_timeout(raw: Any, *, where: str) -> int | None:
    """Validate a ``train_timeout_seconds`` TOML value.

    ``None`` (key omitted) is the INHERIT sentinel — run_once falls back to its
    ``timeout_seconds`` kwarg. Anything present must be a positive integer:
    ``0`` and negatives are rejected at LOAD time rather than silently meaning
    "no cap", because the whole point of the field is that a missing cap
    SIGTERMs the 12h sweep (OPS #2967). Fail-closed at config parse beats
    discovering the disarmed budget 12 hours into a retrain.
    """
    if raw is None:
        return None
    value = int(raw)
    if value <= 0:
        raise ValueError(
            f"{where}: train_timeout_seconds must be > 0; omit the key to inherit (got {value})"
        )
    return value


@dataclass
class _DomainConfig:
    min_improvement_pct: float = 0.05
    min_shadow_weeks: int = 4
    canary_metric: str = "ic"
    retrain_cadence_days: int = 7
    backtest_window_days: int = 180
    # Wall-clock budget (seconds) for a single walk-forward backtest. ``<= 0``
    # disables it. Caps a slow/degenerate domain so it can't consume the whole
    # ``autopilot retrain --all`` systemd budget (12h) and trip a SIGTERM.
    # Applies to BOTH paths: the generic/live backtester bounds its own event
    # loop (OPS #2146/#2160), and the per-sport dispatchers (mlb/nhl/nfl) thread
    # the same budget into their fold loops so an unbounded per-fold retraining
    # sweep can't blow the budget either (OPS #2306). A breach raises
    # ``TimeoutError`` → run_once records a distinct ``backtest_timeout``
    # decision (production left in place, retried next weekly run).
    backtest_timeout_seconds: int = 1800
    # Wall-clock budget (seconds) for the training subprocess. ``None`` means
    # INHERIT the ``timeout_seconds`` kwarg run_once() was called with — it is
    # not "no cap" and it is not zero; the config loader rejects 0 and negatives
    # outright so a typo can never silently disarm the budget. Without a cap the
    # heavy trainers (equities 15-fold CPCV via --pbo, economics R/Stan MCMC)
    # each claimed up to 6h, so any run with two slow domains exceeded the 12h
    # systemd TimeoutStartSec and was SIGTERM'd (OPS #2967). A capped training
    # run records ``train_failed`` (production stays in place, retried next
    # week) rather than killing the whole 7-domain sweep.
    train_timeout_seconds: int | None = None
    # When True, run_once does NOT train its own candidate — it evaluates the
    # newest un-evaluated registry model the domain already produced elsewhere
    # (e.g. crypto's ~6-hourly on-freshness retrain registers experimental
    # models 3-4x/day with zero consumers — flywheel audit #5). Off by default
    # so every other domain keeps training-its-own-candidate behaviour.
    evaluate_newest: bool = False
    # ── ADR-021 PR-C: Layer-1 live-settled confirmation gate ─────────────────
    # ``advisory`` (default): the live gate computes + logs + attaches its verdict
    # but NEVER changes the promote outcome (min_shadow_weeks + canary metric still
    # govern). ``mandatory``: the live gate is a hard AND on top of the canary flow
    # (and the statistical soak becomes the primary soak; min_shadow_weeks stays a
    # FLOOR). Flip to mandatory only after calibrating thresholds on real shadow data.
    live_gate_mode: str = "advisory"
    # Graduated-rule thresholds (frozen into the pre-registration at shadow promotion).
    # See sibyl.autopilot.live_confirmation.LiveGateConfig for the documented defaults.
    live_min_n: int = 12
    live_superiority_n: int = 26
    live_epsilon_degradation: float = 0.01
    live_margin: float = 0.005
    live_max_mismatch_frac: float = 0.5

    def __post_init__(self) -> None:
        if self.canary_metric not in _VALID_CANARY_METRICS:
            msg = (
                f"canary_metric={self.canary_metric!r} invalid; "
                f"must be one of {_VALID_CANARY_METRICS}"
            )
            raise ValueError(msg)
        if self.min_improvement_pct <= 0:
            msg = f"min_improvement_pct must be > 0, got {self.min_improvement_pct}"
            raise ValueError(msg)
        if self.min_shadow_weeks <= 0:
            msg = f"min_shadow_weeks must be > 0, got {self.min_shadow_weeks}"
            raise ValueError(msg)
        if self.live_gate_mode not in _VALID_LIVE_GATE_MODES:
            msg = (
                f"live_gate_mode={self.live_gate_mode!r} invalid; "
                f"must be one of {_VALID_LIVE_GATE_MODES}"
            )
            raise ValueError(msg)


@dataclass
class AutopilotConfig:
    """Per-domain autopilot configuration with a default fallback.

    Loaded from ``configs/autopilot.toml`` via ``AutopilotConfig.load()``.
    Each domain may override the defaults via a ``[domains.<name>]``
    section. Fields not present fall back to the default-section values.
    """

    min_improvement_pct: float = 0.05
    min_shadow_weeks: int = 4
    canary_metric: str = "ic"
    retrain_cadence_days: int = 7
    backtest_window_days: int = 180
    backtest_timeout_seconds: int = 1800
    # ``None`` = inherit run_once()'s ``timeout_seconds`` kwarg. See _DomainConfig.
    train_timeout_seconds: int | None = None
    dry_run: bool = False
    audit_path: str = field(default_factory=_default_audit_path)
    # ── ADR-021 PR-C: Layer-1 live-gate defaults (per-domain overridable) ────
    live_gate_mode: str = "advisory"
    live_min_n: int = 12
    live_superiority_n: int = 26
    live_epsilon_degradation: float = 0.01
    live_margin: float = 0.005
    live_max_mismatch_frac: float = 0.5
    domains: dict[str, _DomainConfig] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path | None = None) -> AutopilotConfig:
        """Read a TOML config file, returning a populated AutopilotConfig.

        Missing file → returns the all-defaults config. Bad TOML raises.
        """
        cfg = cls()
        if path is None:
            return cfg
        p = Path(path)
        if not p.is_file():
            logger.warning("Autopilot config %s not found, using defaults", p)
            return cfg

        import tomllib

        with p.open("rb") as fh:
            raw = tomllib.load(fh)

        defaults = raw.get("defaults", {})
        cfg.min_improvement_pct = float(
            defaults.get("min_improvement_pct", cfg.min_improvement_pct)
        )
        cfg.min_shadow_weeks = int(defaults.get("min_shadow_weeks", cfg.min_shadow_weeks))
        cfg.canary_metric = str(defaults.get("canary_metric", cfg.canary_metric))
        cfg.retrain_cadence_days = int(
            defaults.get("retrain_cadence_days", cfg.retrain_cadence_days)
        )
        cfg.backtest_window_days = int(
            defaults.get("backtest_window_days", cfg.backtest_window_days)
        )
        cfg.backtest_timeout_seconds = int(
            defaults.get("backtest_timeout_seconds", cfg.backtest_timeout_seconds)
        )
        cfg.train_timeout_seconds = _parse_train_timeout(
            defaults.get("train_timeout_seconds", cfg.train_timeout_seconds),
            where="[defaults]",
        )
        cfg.dry_run = bool(defaults.get("dry_run", cfg.dry_run))
        cfg.audit_path = _audit_path_override() or str(defaults.get("audit_path", cfg.audit_path))
        cfg.live_gate_mode = str(defaults.get("live_gate_mode", cfg.live_gate_mode))
        cfg.live_min_n = int(defaults.get("live_min_n", cfg.live_min_n))
        cfg.live_superiority_n = int(defaults.get("live_superiority_n", cfg.live_superiority_n))
        cfg.live_epsilon_degradation = float(
            defaults.get("live_epsilon_degradation", cfg.live_epsilon_degradation)
        )
        cfg.live_margin = float(defaults.get("live_margin", cfg.live_margin))
        cfg.live_max_mismatch_frac = float(
            defaults.get("live_max_mismatch_frac", cfg.live_max_mismatch_frac)
        )

        per_domain = raw.get("domains", {})
        for dname, overrides in per_domain.items():
            if dname not in _VALID_DOMAINS:
                logger.warning("Ignoring unknown domain '%s' in autopilot config", dname)
                continue
            cfg.domains[dname] = _DomainConfig(
                min_improvement_pct=float(
                    overrides.get("min_improvement_pct", cfg.min_improvement_pct)
                ),
                min_shadow_weeks=int(overrides.get("min_shadow_weeks", cfg.min_shadow_weeks)),
                canary_metric=str(overrides.get("canary_metric", cfg.canary_metric)),
                retrain_cadence_days=int(
                    overrides.get("retrain_cadence_days", cfg.retrain_cadence_days)
                ),
                backtest_window_days=int(
                    overrides.get("backtest_window_days", cfg.backtest_window_days)
                ),
                backtest_timeout_seconds=int(
                    overrides.get("backtest_timeout_seconds", cfg.backtest_timeout_seconds)
                ),
                train_timeout_seconds=_parse_train_timeout(
                    overrides.get("train_timeout_seconds", cfg.train_timeout_seconds),
                    where=f"[domains.{dname}]",
                ),
                evaluate_newest=bool(overrides.get("evaluate_newest", False)),
                live_gate_mode=str(overrides.get("live_gate_mode", cfg.live_gate_mode)),
                live_min_n=int(overrides.get("live_min_n", cfg.live_min_n)),
                live_superiority_n=int(overrides.get("live_superiority_n", cfg.live_superiority_n)),
                live_epsilon_degradation=float(
                    overrides.get("live_epsilon_degradation", cfg.live_epsilon_degradation)
                ),
                live_margin=float(overrides.get("live_margin", cfg.live_margin)),
                live_max_mismatch_frac=float(
                    overrides.get("live_max_mismatch_frac", cfg.live_max_mismatch_frac)
                ),
            )
        return cfg

    def for_domain(self, domain: str) -> _DomainConfig:
        """Return effective config for ``domain``, with defaults filled in."""
        if domain in self.domains:
            return self.domains[domain]
        return _DomainConfig(
            min_improvement_pct=self.min_improvement_pct,
            min_shadow_weeks=self.min_shadow_weeks,
            canary_metric=self.canary_metric,
            retrain_cadence_days=self.retrain_cadence_days,
            backtest_window_days=self.backtest_window_days,
            backtest_timeout_seconds=self.backtest_timeout_seconds,
            train_timeout_seconds=self.train_timeout_seconds,
            live_gate_mode=self.live_gate_mode,
            live_min_n=self.live_min_n,
            live_superiority_n=self.live_superiority_n,
            live_epsilon_degradation=self.live_epsilon_degradation,
            live_margin=self.live_margin,
            live_max_mismatch_frac=self.live_max_mismatch_frac,
        )


# ---------------------------------------------------------------------------
# Outcome dataclasses
# ---------------------------------------------------------------------------


@dataclass
class RetrainOutcome:
    """Record of a single ``run_once()`` invocation per domain."""

    domain: str
    candidate_model_id: str | None
    production_model_id: str | None
    prod_metrics: dict[str, Any] = field(default_factory=dict)
    cand_metrics: dict[str, Any] = field(default_factory=dict)
    # "promoted_to_shadow" | "rejected" | "no_production" | "no_production_held"
    # (mandatory: empty slot left for the operator) | "train_failed"
    decision: str = ""
    reason: str = ""
    timestamp: str = ""
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Audit trail (append-only JSONL, atomic per-line append)
# ---------------------------------------------------------------------------


def _append_audit(path: str | Path, event: dict[str, Any]) -> None:
    """Append a JSON line to the audit trail.

    ``open(..., "a")`` on POSIX is atomic for writes <= PIPE_BUF (4kb on
    Linux). Our event payloads are small (< 1kb), so a single ``write()``
    suffices. Caller is responsible for serialising in autopilot context.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, default=str, sort_keys=True) + "\n"
    with p.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


# ---------------------------------------------------------------------------
# Subprocess training helper
# ---------------------------------------------------------------------------


@dataclass
class _TrainResult:
    returncode: int
    stdout: str
    stderr: str
    output_dir: Path | None


#: Extra trainer flags the AUTOPILOT needs on top of the shared
#: ``_TRAIN_COMMANDS`` dispatch. ``sibyl train equities`` computes no PBO by
#: default (``EquitiesTrainerConfig.compute_pbo = False``), so without ``--pbo``
#: the ``pbo_gate_passed`` verdict that
#: :data:`_PBO_VERDICT_REQUIRED_DOMAINS` fail-closes on could never exist and
#: every equities candidate would be blocked. Keep the two in lockstep.
#: Cost: one CPCV pass (C(6,2) = 15 purged refits) per weekly equities retrain.
_EXTRA_TRAIN_FLAGS: dict[str, list[str]] = {"equities": ["--pbo"]}


def _resolve_train_command(domain: str, output_dir: Path) -> list[str]:
    base = _TRAIN_COMMANDS.get(domain)
    if base is None:
        msg = f"No train command registered for domain '{domain}'"
        raise ValueError(msg)
    return [*base, *_EXTRA_TRAIN_FLAGS.get(domain, []), "--output", str(output_dir)]


def _run_training_subprocess(
    domain: str,
    output_dir: Path,
    *,
    timeout_seconds: int = 21_600,
    runner: Any = None,
) -> _TrainResult:
    """Invoke the domain trainer as a subprocess, return its outcome.

    ``runner`` is injectable for tests — defaults to ``subprocess.run``.
    """
    cmd = _resolve_train_command(domain, output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    runner = runner or subprocess.run

    try:
        completed = runner(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        # exc.stdout may be bytes if capture_output=True without text=True;
        # since we set text=True it's str, but mypy can't see that.
        timeout_stdout = exc.stdout or ""
        if isinstance(timeout_stdout, bytes):
            timeout_stdout = timeout_stdout.decode("utf-8", errors="replace")
        return _TrainResult(
            returncode=124,
            stdout=timeout_stdout,
            stderr=f"Training timed out after {timeout_seconds}s",
            output_dir=output_dir,
        )
    except OSError as exc:
        return _TrainResult(
            returncode=127,
            stdout="",
            stderr=f"Failed to launch trainer: {exc}",
            output_dir=output_dir,
        )

    return _TrainResult(
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
        output_dir=output_dir,
    )


_MODEL_ID_RE = re.compile(r"\b([a-z]+_v[0-9]+[a-z]*)\b")


def _detect_new_model_id(
    domain: str,
    train_output: str,
    registry: ModelRegistry,
    pre_known_ids: set[str],
) -> str | None:
    """Discover the newly-registered model ID after a training run.

    Strategy:
      1. Scan the trainer's stdout/stderr for ``<domain>_v<N>[suffix]``.
      2. Otherwise, diff the registry against ``pre_known_ids`` and
         return the first new entry that matches the domain.
    """
    for match in _MODEL_ID_RE.findall(train_output):
        match_str: str = match
        if match_str.startswith(f"{domain}_v") and registry.get(match_str) is not None:
            return match_str

    for entry in registry.list_all(domain=domain):
        if entry.model_id not in pre_known_ids:
            return entry.model_id
    return None


# Statuses that mean a model is already production, already shadow-soaking, or
# already evaluated-and-rejected (autopilot deprecates losers) — so they are
# NOT fresh candidates for the eval-newest path.
# Statuses that are NOT retrain/eval candidates. paper_active (WS1) is an
# active PAPER-serving tier (a self-proven candidate mid-soak) — excluding it
# keeps the retrain loop from re-selecting and overwriting an actively-serving
# paper model out from under it, exactly as for production/shadow_production.
_NON_CANDIDATE_STATUSES = frozenset(
    {"production", "shadow_production", "paper_active", "deprecated"}
)


def _select_newest_candidate(domain: str, registry: ModelRegistry) -> ModelEntry | None:
    """Newest un-evaluated registry model for ``domain`` (eval-newest mode).

    Picks the most-recently-registered experimental model that isn't already
    production / shadow / deprecated — i.e. the freshest candidate the domain's
    own retrain cadence produced (crypto's on-freshness loop registers one
    every ~6h with no consumer). Returns None when nothing fresh exists.
    """

    def _ts(entry: ModelEntry) -> datetime:
        raw = entry.registered_at or entry.trained_at or ""
        try:
            t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return t if t.tzinfo else t.replace(tzinfo=UTC)
        except (TypeError, ValueError):
            return datetime.min.replace(tzinfo=UTC)

    candidates = [
        e
        for e in registry.list_all(domain=domain)
        if getattr(e, "status", None) not in _NON_CANDIDATE_STATUSES
    ]
    if not candidates:
        return None
    return max(candidates, key=_ts)


# ---------------------------------------------------------------------------
# Backtest helpers
# ---------------------------------------------------------------------------


def _read_trainer_metrics(model_dir: Path) -> dict[str, Any]:
    """LOSSLESS load of a trained model's own metrics. Empty on miss.

    Two artifact shapes exist and the autopilot must read both:

    * ``metrics.json`` — flat dict (crypto trainer, ``crypto/trainer.py``).
    * ``metadata.json`` with the metrics NESTED under ``["metrics"]`` — the
      shape ``EquitiesModelTrainer._save_artifacts`` actually writes. The
      equities trainer has never written a ``metrics.json``, so the previous
      ``metrics.json``-only read meant the trainer's real CPCV ``pbo``, its
      ``pbo_n_splits`` witness and its ``pbo_gate_passed`` verdict reached the
      promotion gate for exactly zero equities candidates.

    Values are returned AS WRITTEN — no float coercion. That matters for the
    two shapes that carry the failure signal: a ``null`` ``pbo`` (the CPCV
    "unmeasurable" sentinel) and the ``pbo_gate_reason`` string, both of which
    :func:`_read_metrics_json` silently drops.
    """
    for name, extract in (
        ("metrics.json", lambda d: d),
        ("metadata.json", lambda d: d.get("metrics")),
    ):
        path = model_dir / name
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        metrics = extract(data)
        if isinstance(metrics, dict):
            return dict(metrics)
    return {}


def _read_metrics_json(path: Path) -> dict[str, float]:
    """Best-effort NUMERIC load of ``models/<id>/metrics.json``. Empty on miss.

    Deliberately lossy: every value is float-coerced and non-numeric keys are
    DROPPED, because the callers here (``_attribution_proxy_metric``, the
    no-production audit snapshot) consume the result as plain floats.

    Do NOT route a boolean verdict or a reason string through this function —
    a ``null`` becomes absent and a string becomes absent, so a failed run
    arrives looking identical to a clean one. Use :func:`_read_trainer_metrics`
    for anything the promotion gate must reason about.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, float] = {}
    for k, v in data.items():
        try:
            out[k] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def _backtest_metrics_from_result(result: Any) -> dict[str, float]:
    """Extract ic/sharpe/hit_rate-shaped metrics from a backtest result.

    The walk-forward harness emits a ``LiveBacktestResult`` with sharpe,
    win_rate, total_return_pct, etc. We map these onto the canary
    metric vocabulary the gate expects.

    ADR-021 P0c follow-up: this generic (crypto) extractor now also emits
    the DSR inputs the overfitting gate needs — ``n_observations`` (= the
    number of daily-return observations the Sharpe is computed from,
    == ``days_traded`` == ``len(equity_curve)``) and ``n_trials`` (= 1,
    a single head-to-head candidate at gate time). This is the generic
    walk-forward's analogue of ``_run_equities_walk_forward``'s DSR
    emission, so crypto (now in ``_DSR_FAILCLOSED_DOMAINS``) can have its
    Sharpe deflated rather than rubber-stamped. A degenerate backtest
    (``days_traded`` < 2 — e.g. missing data) yields ``n_observations`` < 2,
    which makes the gate FAIL CLOSED (reject the candidate, not crash);
    that same degenerate backtest already produces a zeroed Sharpe that
    fails the canary gate, so emitting honest inputs adds rigor without
    newly blocking a candidate that was otherwise promotable.
    """
    if result is None:
        return {}
    summary = result.summary() if hasattr(result, "summary") else {}
    out: dict[str, float] = {}
    sharpe = summary.get("sharpe_ratio")
    if isinstance(sharpe, (int, float)):
        out["sharpe"] = float(sharpe)
    win_rate = summary.get("win_rate")
    if isinstance(win_rate, (int, float)):
        out["hit_rate"] = float(win_rate)
    # `ic` is not a native walk-forward output. We approximate via the
    # ratio of approved-to-generated signals as a *very* rough proxy
    # so the gate has something to rank when nothing else is available.
    sig_gen = summary.get("signals_generated", 0)
    sig_app = summary.get("signals_approved", 0)
    if isinstance(sig_gen, (int, float)) and sig_gen > 0:
        out["ic"] = float(sig_app) / float(sig_gen)
    # ── ADR-021 P0c: DSR inputs (mirror _run_equities_walk_forward) ──────
    # n_observations = the daily-return observation count behind the
    # Sharpe; n_trials = 1 (single head-to-head candidate, no sweep).
    # Emitted alongside the Sharpe so the fail-closed overfitting gate can
    # deflate it. days_traded is always present in LiveBacktestResult's
    # summary; guard the type defensively for non-standard result shapes.
    days_traded = summary.get("days_traded")
    if isinstance(days_traded, (int, float)):
        out["n_observations"] = float(days_traded)
    out["n_trials"] = float(_CRYPTO_DSR_N_TRIALS)
    return out


def _nfl_metrics_from_report(report: Any) -> dict[str, float]:
    """Map ``NFLBacktester.BacktestReport`` → canary gate shape.

    Audit 2026-05-21 F11.nfl. The NFL backtester scores PREDICTION
    accuracy (Brier + win_accuracy), not portfolio performance, so the
    canary triple has slightly different semantics:

    - ``hit_rate`` ← aggregate ``win_accuracy`` across all season
      reports' predictions. Direct: fraction of games where
      ``predicted_win_prob >= 0.5`` matched the ``home_won`` outcome.
    - ``ic`` ← Brier skill score = ``1 - aggregate_brier / 0.25``.
      0.25 is the Brier of a 50%-on-everything constant predictor.
      Positive values mean the model adds information vs uninformed;
      bounded conceptually in (-∞, 1].
    - ``sharpe`` ← not emitted. NFL backtester doesn't track portfolio
      PnL; only ROI proxies per-season. The canary gate treats missing
      keys as tie. With ic + hit_rate emitted, the gate's ``>=2 wins``
      rule requires both to be wins (vs 2-of-3 normally).

    Future enhancement: extend NFL backtester to track simulated
    portfolio PnL (Kelly-sized) so a real Sharpe is computable. Out
    of scope for the F11 substrate PR.
    """
    # Shared win-probability mapper — identical math for NFL/NHL/MLB reports,
    # all of which expose season_reports[].predictions[].{predicted_win_prob,
    # home_won}. See sibyl.backtesting.winprob.winprob_metrics.
    from sibyl.backtesting.winprob import winprob_metrics

    return winprob_metrics(report)


# Below this many return observations, a Sharpe carries so little evidence that
# NO deflation can certify it — the DSR's estimator variance is
# ``(1 + SR²/2)/(n − 1)``, so n = 4 leaves 3 degrees of freedom. The gate still
# runs (fail-closed is the right default), but the rejection is measurement
# STARVATION, not a verdict on the model, and the log must say which.
# 20 ≈ five years of quarterly rebalances — still thin, but the point where the
# estimator's standard error stops dominating the statistic.
_DSR_MIN_INFORMATIVE_OBSERVATIONS = 20


def _warn_if_dsr_measurement_starved(
    domain: str, *, n_observations: float, window_days: int
) -> None:
    """Log (loudly, once per gate run) when the DSR is being asked to certify
    skill from too few observations to carry any.

    Observe-only: never mutates metrics, never changes the decision. It exists
    so an operator reading a ``REJECT (overfitting): DSR 0.19 < 0.5 (selection
    bias)`` line is not misled — at n ≈ 4 the binding constraint is the sample,
    not selection bias, and the repair is a longer window / higher-frequency
    return series, NOT a looser threshold.
    """
    if n_observations >= _DSR_MIN_INFORMATIVE_OBSERVATIONS:
        return
    logger.warning(
        "autopilot[%s]: DSR is MEASUREMENT-STARVED — n_observations=%.0f (< %d) from a "
        "%d-day backtest window. A correct deflation on this few observations is still "
        "not evidence: any REJECT here reflects the sample size, not selection bias, and "
        "any PASS would reflect an accident. Widen backtest_window_days or score the "
        "Sharpe on a higher-frequency return series before reading this gate as a verdict.",
        domain,
        n_observations,
        _DSR_MIN_INFORMATIVE_OBSERVATIONS,
        window_days,
    )


def _run_equities_walk_forward(model_dir: str, window_days: int) -> dict[str, Any]:
    """Run equities walk-forward backtest via EquityBacktester.

    Mirrors scripts/freeze_baseline.py::_run_equities so the autopilot
    and the freeze step produce identical metrics. Window is today−N
    days → today, where N = backtest_window_days (defaults match the
    canary gate's BACKTEST_WINDOW_DAYS = 252).

    ONE DELIBERATE DIVERGENCE from freeze_baseline (2026-08-01): ``sharpe``
    here is PER-REBALANCE-PERIOD, because it is a DSR input and the DSR's
    estimator variance is per-observation (see the units block below).
    ``freeze_baseline`` writes the ANNUALIZED figure, which this function
    also emits — under ``sharpe_annualized`` — so the two stay directly
    comparable on that key.
    """
    from datetime import date

    from sibyl.domains.equities.backtest import BacktestConfig, EquityBacktester

    end = date.today()
    start = end - timedelta(days=window_days)

    config = BacktestConfig(
        top_n_stocks=20,
        rebalance_frequency_days=63,  # quarterly — matches production
        benchmark_ticker="VTI",
        transaction_cost_bps=5,
        equal_weight=True,
        use_regime=False,
    )
    bt = EquityBacktester(config=config, model_dir=model_dir, use_value_scorer=True)
    result = bt.run(start=start.isoformat(), end=end.isoformat())

    # ── DSR units (2026-08-01) ──────────────────────────────────────────
    # ``EquityBacktester._compute_metrics`` returns an ANNUALIZED Sharpe
    # (annualized excess return / annualized vol, where ``annualized_vol =
    # period_vol * sqrt(365.25 / rebalance_frequency_days)``), but pairs it
    # here with ``n_observations = result.n_periods`` — REBALANCE PERIODS.
    # Bailey & López de Prado's DSR needs both in the SAME per-observation
    # units: its estimator variance is
    # ``(1 - skew*SR + (kurt-1)/4 * SR^2) / (n - 1)``, which is only the
    # variance of a PER-OBSERVATION Sharpe (cf.
    # ``research/strategy_tournament.per_period_sharpe``'s docstring, the
    # repo's other DSR caller, which de-annualizes for exactly this reason).
    # Feeding the annualized number inflated the Sharpe by
    # ``sqrt(365.25/63) ~= 2.408`` at the quarterly cadence, which inflated
    # the DSR — the LENIENT direction, partially cancelling the same day's
    # ``_EQUITIES_DSR_N_TRIALS`` 1 -> 2 tightening.
    #
    # ``sharpe`` (the key the gate and the canary read) is therefore the
    # per-period figure; ``sharpe_annualized`` preserves the operator-facing
    # number and ``sharpe_annualization_factor`` records the exact divisor so
    # the conversion is auditable and reversible from the artifact alone.
    # The canary comparison is UNAFFECTED: it scores relative deltas
    # ``(cand - prod)/|prod|``, production and candidate both run through this
    # same function, and a common positive rescale cancels.
    _periods_per_year = 365.25 / float(config.rebalance_frequency_days)
    _annualization = math.sqrt(_periods_per_year)
    _sharpe_annualized = float(result.sharpe_ratio)

    metrics: dict[str, Any] = {
        "sharpe": _sharpe_annualized / _annualization,
        "sharpe_annualized": _sharpe_annualized,
        "sharpe_annualization_factor": _annualization,
        "hit_rate": float(result.hit_rate),
        "information_ratio": float(result.information_ratio),
        "annualized_return": float(result.annualized_return),
        "annualized_vol": float(result.annualized_vol),
        "max_drawdown": float(result.max_drawdown),
        "excess_return": float(result.excess_return),
        "tracking_error": float(result.tracking_error),
        "n_periods": float(result.n_periods),
        # ── ADR-021 P0c: overfitting-gate (DSR) inputs ──────────────────
        # The Deflated Sharpe Ratio needs the number of return
        # observations and the number of trials the winner was selected
        # from. ``n_observations`` = the rebalance periods that feed the
        # Sharpe (``result.n_periods``); ``n_trials`` = 1 because the
        # autopilot evaluates a single head-to-head candidate here (it is
        # NOT running a sweep at gate time — an honest scalar, not a
        # guess). Emitting these lets the gate FAIL CLOSED on a Sharpe it
        # cannot deflate instead of auto-passing every candidate.
        #
        # KNOWN STARVATION, stated rather than papered over: at the
        # autopilot's own defaults (``backtest_window_days=252``,
        # ``rebalance_frequency_days=63``) this is ~4. Four quarterly returns
        # cannot certify skill under ANY deflation — a correct gate on 4
        # observations is still not evidence. See
        # ``_warn_if_dsr_measurement_starved``.
        "n_observations": float(result.n_periods),
        "n_trials": float(_EQUITIES_DSR_N_TRIALS),
    }
    _warn_if_dsr_measurement_starved(
        "equities", n_observations=float(result.n_periods), window_days=window_days
    )
    # Thread the trainer's own overfitting evidence onto the gate's inputs:
    # the real CPCV `pbo`, its `pbo_n_splits` WITNESS (what lets the gate tell
    # a measured PBO from a vacuous one — a run whose folds were all emptied
    # used to report the best possible 0.0), and the trainer's fail-closed
    # VERDICT (`pbo_gate_passed` + `pbo_gate_reason`).
    #
    # Read via `_read_trainer_metrics`, NOT `_read_metrics_json`, for two
    # reasons that each independently broke this path:
    #   1. the equities trainer writes `metadata.json` (metrics nested), never
    #      a `metrics.json` — so the old read returned {} for every equities
    #      model and nothing here was ever populated; and
    #   2. float coercion DROPS a `null` pbo and the reason string, erasing the
    #      exact signals that distinguish an unmeasurable run from a clean one.
    #
    # A present-but-null `pbo` is forwarded AS NULL on purpose: that is the
    # splitter's explicit insufficient-data signal and `check_overfitting`'s
    # vacuity check keys on it.
    trained = _read_trainer_metrics(Path(model_dir))
    n_splits = trained.get("pbo_n_splits")
    if "pbo" in trained:
        pbo = trained["pbo"]
        metrics["pbo"] = float(pbo) if pbo is not None else None
        metrics["pbo_n_splits"] = float(n_splits) if n_splits is not None else 0.0
    elif n_splits is not None:
        metrics["pbo_n_splits"] = float(n_splits)
    for key in (PBO_VERDICT_KEY, PBO_VERDICT_REASON_KEY):
        if key in trained:
            metrics[key] = trained[key]
    return metrics


def _run_nfl_walk_forward(model_dir: str, max_runtime_seconds: int = 0) -> dict[str, float]:
    """Run NFL walk-forward backtest via NFLBacktester.

    Audit 2026-05-21 F11.nfl. Unlike equities (which uses a day-window
    via ``backtest_window_days``), NFL's natural unit is the season —
    a "window" makes no sense mid-season. We default to the
    ``train_start=2022`` season pattern (modern feature-set horizon;
    earlier seasons have data-quality issues per the train_nfl.R
    history). The window-days parameter is ignored here.

    ``max_runtime_seconds`` bounds the per-fold retraining sweep (OPS #2306);
    a breach raises ``TimeoutError`` which propagates to ``run_once`` as a
    ``backtest_timeout`` decision. ``<= 0`` disables the bound.
    """
    from sibyl.domains.nfl.backtest import NFLBacktester
    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    backtester = NFLBacktester(db=db, model_dir=model_dir)
    report = backtester.run(train_start=2022, max_runtime_seconds=max_runtime_seconds)
    return _nfl_metrics_from_report(report)


def _run_nhl_walk_forward(model_dir: str, max_runtime_seconds: int = 0) -> dict[str, float]:
    """Run NHL walk-forward backtest via NHLBacktester (F11.nhl).

    Season-unit walk-forward over PostgreSQL ``nhl_games``; the window-days
    parameter is ignored (a "window" makes no sense mid-season). Fail-soft:
    any error (missing data, trainer failure) logs and returns ``{}`` so the
    gate reports NO_BASELINE rather than crashing the autopilot.

    ``max_runtime_seconds`` bounds the per-fold retraining sweep (OPS #2306).
    A budget breach raises ``TimeoutError`` and is re-raised (NOT swallowed to
    NO_BASELINE) so ``run_once`` records the distinct ``backtest_timeout``
    decision. ``<= 0`` disables the bound.
    """
    from sibyl.backtesting.winprob import winprob_metrics

    try:
        from sibyl.domains.nhl.backtest import NHLBacktester
        from sibyl.domains.nhl.db import NHLDatabase

        db = NHLDatabase()
        report = NHLBacktester(db=db, model_dir=model_dir).run(
            train_start=2022, max_runtime_seconds=max_runtime_seconds
        )
        return winprob_metrics(report)
    except TimeoutError:
        # Wall-clock breach is an operational skip, not a metric rejection — let
        # it propagate so run_once records `backtest_timeout` and one runaway
        # leg can't SIGTERM the whole sweep (OPS #2306).
        raise
    except Exception as exc:  # noqa: BLE001 — never let a backtest failure halt the loop
        logger.warning(
            "F11.nhl: NHL walk-forward backtest failed (%s); gate will report NO_BASELINE. %s",
            type(exc).__name__,
            exc,
        )
        return {}


def _run_mlb_walk_forward(model_dir: str, max_runtime_seconds: int = 0) -> dict[str, float]:
    """Run MLB walk-forward backtest via MLBBacktester (F11.mlb).

    Season-unit walk-forward over PostgreSQL ``mlb_games``; window-days ignored.
    Fail-soft → ``{}`` (NO_BASELINE) on any error.

    ``max_runtime_seconds`` bounds the per-fold retraining sweep (OPS #2306).
    A budget breach raises ``TimeoutError`` and is re-raised (NOT swallowed to
    NO_BASELINE) so ``run_once`` records the distinct ``backtest_timeout``
    decision. ``<= 0`` disables the bound.
    """
    from sibyl.backtesting.winprob import winprob_metrics

    try:
        from sibyl.domains.mlb.backtest import MLBBacktester
        from sibyl.domains.mlb.db import MLBDatabase

        db = MLBDatabase()
        report = MLBBacktester(db=db, model_dir=model_dir).run(
            train_start=2021, max_runtime_seconds=max_runtime_seconds
        )
        return winprob_metrics(report)
    except TimeoutError:
        # Wall-clock breach is an operational skip, not a metric rejection — let
        # it propagate so run_once records `backtest_timeout` and one runaway
        # leg can't SIGTERM the whole sweep (OPS #2306).
        raise
    except Exception as exc:  # noqa: BLE001 — never let a backtest failure halt the loop
        logger.warning(
            "F11.mlb: MLB walk-forward backtest failed (%s); gate will report NO_BASELINE. %s",
            type(exc).__name__,
            exc,
        )
        return {}


def _restart_serving_after_promotion(domain: str, *, dry_run: bool) -> None:
    """Try-restart the domain's serving daemon so a tier flip propagates.

    A thin shim over ``serving_restart.restart_after_promotion``, which owns
    the single BaseException-tight boundary shared with ``sports_promotion``.
    This used to carry its own ``except Exception`` wrapper; having two
    fail-soft boundaries with different widths was how the sports path ended
    up with none at all (it called the raw helper). One boundary, both callers.
    """
    from sibyl.autopilot.serving_restart import restart_after_promotion

    logger.info("promotion serving-restart: %s", restart_after_promotion(domain, dry_run=dry_run))


def _run_economics_walk_forward(model_dir: str) -> dict[str, float]:
    """Run economics backtest via EconomicsBacktester (F11.economics).

    Economics is event-driven, not season/window based: the rule-based +
    Bayesian model is scored against the known FOMC/CPI/GDP/payrolls event
    history (``generate_*_events``). ``model_dir`` MUST be threaded into the
    model: it is where the Bayesian posterior lives
    (``<model_dir>/bayesian/posterior.json`` + per-indicator posteriors), i.e.
    the entire artifact the weekly R/Stan retrain produces. Dropping it (the
    pre-P0-2 bug) scored the same default-constructed rule-based model for
    BOTH production and candidate — identical metrics, certain rejection, and
    a production posterior silently frozen for months. Maps
    EconomicsBacktestResult → the canary gate's {hit_rate, ic}: hit_rate ←
    accuracy, ic ← Brier skill score. Fail-soft → {}.
    """
    try:
        from sibyl.domains.economics.backtest import EconomicsBacktester
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=model_dir)
        backtester = EconomicsBacktester(model=model)
        events = EconomicsBacktester.generate_fed_events()
        events.extend(EconomicsBacktester.generate_cpi_events())
        events.extend(EconomicsBacktester.generate_gdp_events())
        events.extend(EconomicsBacktester.generate_payrolls_events())
        result = backtester.run(events)
        if result.n_events == 0:
            return {}
        return {
            "hit_rate": float(result.accuracy),
            "ic": float(1.0 - result.brier_score / 0.25),
        }
    except Exception as exc:  # noqa: BLE001 — never let a backtest failure halt the loop
        logger.warning(
            "F11.economics: economics backtest failed (%s); gate will report NO_BASELINE. %s",
            type(exc).__name__,
            exc,
        )
        return {}


def _run_walk_forward(
    *,
    domain: str,
    model_dir: str,
    backtest_window_days: int,
    config_runner: Any | None = None,
    backtest_timeout_seconds: int = 0,
) -> dict[str, Any]:
    """Run one walk-forward backtest for the given (domain, model_dir).

    ``config_runner`` is a hook that lets tests bypass the heavyweight
    backtester. When None, dispatches per-domain (F11, audit 2026-05-21):

      - ``equities`` → ``EquityBacktester`` (data/equities/* parquets)
      - ``nfl`` → ``NFLBacktester`` (postgres ``games`` + ``plays``)
      - ``nhl`` → ``NHLBacktester`` (postgres ``nhl_games``, win-prob)
      - ``mlb`` → ``MLBBacktester`` (postgres ``mlb_games``, win-prob)
      - ``economics`` → ``EconomicsBacktester`` (FOMC/CPI/GDP/payrolls events)
      - ``weather`` → not yet implemented; logs a clear "F11 sub-item not
        implemented" warning and returns ``{}`` (gate then reports NO_BASELINE)
      - ``crypto`` (and any other generic-loader-compatible domain)
        → ``WalkForwardLiveBacktester`` as before

    See TODOS.md F11 for the per-domain implementation queue.
    """
    if config_runner is not None:
        runner_result: dict[str, Any] = config_runner(domain, model_dir, backtest_window_days)
        return runner_result

    if domain == "equities":
        return _run_equities_walk_forward(model_dir, backtest_window_days)

    if domain == "nfl":
        return _run_nfl_walk_forward(model_dir, backtest_timeout_seconds)

    if domain == "nhl":
        return _run_nhl_walk_forward(model_dir, backtest_timeout_seconds)

    if domain == "mlb":
        return _run_mlb_walk_forward(model_dir, backtest_timeout_seconds)

    if domain == "economics":
        return _run_economics_walk_forward(model_dir)

    if domain == "weather":
        logger.warning(
            "F11 partial: per-domain backtester dispatch for %r not yet "
            "implemented — needs domain-specific historical-data loader. "
            "Returning empty metrics; gate will report NO_BASELINE. "
            "See TODOS.md F11 for next-PR scope.",
            domain,
        )
        return {}

    from sibyl.backtesting.walk_forward_live import (
        LiveBacktestConfig,
        WalkForwardLiveBacktester,
    )

    end = datetime.now(UTC).date()
    start = end - timedelta(days=int(backtest_window_days))
    bt_config = LiveBacktestConfig(
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        domain=domain,
        model_dir=model_dir,
        max_runtime_seconds=backtest_timeout_seconds if backtest_timeout_seconds > 0 else None,
    )
    backtester = WalkForwardLiveBacktester(bt_config)
    result = asyncio.run(backtester.run())
    if getattr(result, "timed_out", False):
        # A slow/degenerate feed blew the wall-clock budget. Never compare on a
        # truncated, unrepresentative partial backtest — and, crucially, stop
        # this one domain from consuming the whole `autopilot retrain --all`
        # systemd budget and tripping a SIGTERM timeout (OPS #2146/#2160).
        # Raise (rather than fail soft to empty metrics) so run_once can record
        # a DISTINCT `backtest_timeout` audit decision — an operational skip is
        # not a metric rejection, and the audit trail should name starved
        # domains explicitly (ported from PR #1208).
        msg = (
            f"{domain} walk-forward backtest exceeded its "
            f"{backtest_timeout_seconds}s wall-clock budget (truncated partial result)"
        )
        logger.error(msg)
        raise TimeoutError(msg)
    return _backtest_metrics_from_result(result)


# ---------------------------------------------------------------------------
# Live-settled confirmation gate (ADR-021 PR-C, Layer 1) — fail-soft helpers
# ---------------------------------------------------------------------------


def _resolve_registry_db(registry: ModelRegistry, db: Any) -> Any:
    """Resolve a DB handle for the live gate WITHOUT ever connecting in tests.

    Returns the explicit ``db`` when given; otherwise the registry's PG handle
    ONLY when the registry is PG-backed (a JSON-backed registry returns None so a
    test never triggers a real ``get_db()`` connection). Any error → None
    (fail-soft: the live gate is skipped, never crashes the loop).
    """
    if db is not None:
        return db
    try:
        if getattr(registry, "_backend", None) == "pg":
            return registry._get_db()
    except Exception:  # noqa: BLE001 — fail-soft: no live gate rather than a crash
        logger.debug("live-gate: could not resolve registry DB; skipping", exc_info=True)
    return None


def _live_gate_config(domain_cfg: _DomainConfig) -> Any:
    """Build a ``LiveGateConfig`` from the per-domain autopilot config."""
    from sibyl.autopilot.live_confirmation import LiveGateConfig

    return LiveGateConfig(
        min_n=domain_cfg.live_min_n,
        superiority_n=domain_cfg.live_superiority_n,
        epsilon_degradation=domain_cfg.live_epsilon_degradation,
        margin=domain_cfg.live_margin,
        max_mismatch_frac=domain_cfg.live_max_mismatch_frac,
    )


def _weather_serving_interlock(domain: str) -> str | None:
    """Why an AUTOMATIC weather write into a serving tier is refused, or None.

    RSI S2' (panel ruling 2026-09-26). The weather book serves its pinned ``model_dir``,
    not the registry's ``production`` or ``paper_active`` weather row, so promoting a
    weather model into either would make the registry name one model while the book
    trades another. Until RSI S3 makes the book serve the registry's row
    (:data:`sibyl.domains.weather.serving.SERVES_REGISTRY_PRODUCTION`), the autopilot
    HOLDS instead of writing: the live verdict is still computed and archived with the
    decision, and nothing moves. The operator's manual ``sibyl model promote`` is not
    refused; it warns (``cli.models_cli``). No lock is taken: while this refuses, no
    automatic weather serving-tier write exists to race. S3 must take the family's
    registration lock when it lifts this.
    """
    if (domain or "").lower() != "weather":
        return None
    # FAIL-CLOSED: a capability that cannot be read is not a capability. Any fault in
    # reading it (an import, a missing attribute) holds instead of proceeding.
    try:
        from sibyl.domains.weather import serving

        if serving.SERVES_REGISTRY_PRODUCTION is True:
            return None
        return f"WEATHER SERVING INTERLOCK (RSI S3 not deployed): {serving.NOT_SERVED_CONSEQUENCE}"
    except Exception as exc:  # noqa: BLE001 — every fault holds
        return (
            f"WEATHER SERVING INTERLOCK (capability unreadable, held): {type(exc).__name__}: {exc}"
        )


def _pre_register_shadow_trial(
    registry: ModelRegistry,
    db: Any,
    domain: str,
    cand_entry: ModelEntry,
    prod_entry: ModelEntry,
    domain_cfg: _DomainConfig,
) -> None:
    """Pre-register a live-gate trial when a challenger earns shadow_production.

    Freezes the incumbent (= current production) + metric + thresholds so the later
    live confirmation cannot cherry-pick its baseline or window (anti hypothesis-
    shopping). Only a domain in ``LIVE_GATE_DOMAINS`` (equities, crypto, weather, and the
    binary-ledger domains mlb/nfl/nhl/economics) is pre-registered; any other domain
    has no live gate to register for, and its verdict is the deferral itself
    (``_compute_live_confirmation``). Fail-soft: any DB error is swallowed (a
    missing pre-registration just makes the gate INSUFFICIENT, never a wrong
    promotion).
    """
    from sibyl.autopilot.live_confirmation import LIVE_GATE_DOMAINS, pre_register_trial

    if domain not in LIVE_GATE_DOMAINS:
        return
    resolved = _resolve_registry_db(registry, db)
    if resolved is None:
        logger.debug(
            "live-gate: no DB to pre-register %s shadow trial for %s; skipping",
            domain,
            cand_entry.model_id,
        )
        return
    try:
        pre_register_trial(
            resolved,
            model_id=cand_entry.model_id,
            model_version=int(cand_entry.version),
            domain=domain,
            incumbent_id=prod_entry.model_id,
            incumbent_version=int(prod_entry.version),
            config=_live_gate_config(domain_cfg),
        )
    except Exception:  # noqa: BLE001 — pre-registration is never load-bearing
        logger.warning(
            "live-gate: failed to pre-register shadow trial for %s/%s; continuing",
            domain,
            cand_entry.model_id,
            exc_info=True,
        )


def _compute_live_confirmation(
    registry: ModelRegistry,
    db: Any,
    domain: str,
    shadow_entry: ModelEntry,
    domain_cfg: _DomainConfig,
    live_confirmation_fn: Any | None,
    now: datetime | None = None,
) -> Any:
    """Compute the Layer-1 live confirmation for a shadow model.

    ``live_confirmation_fn`` is injectable for tests (defaults to the real
    :func:`sibyl.autopilot.live_confirmation.live_confirmation`). ``now`` is the
    canary's clock, forwarded as the evaluation instant (only weather reads it: the
    latest daily look it may take).

    A domain outside ``LIVE_GATE_DOMAINS`` gets its verdict directly — an
    INSUFFICIENT ``LiveConfirmation`` whose verdict is ``DEFERRED_DOMAIN``
    (``passed=False``; the reason says the domain has no live gate), built by
    ``deferred_domain_confirmation`` — without calling ``live_confirmation_fn``:
    there is nothing to read, so it can neither fail nor come back ``None``. (Calling the real
    function would answer ``NO_PRE_REGISTRATION`` instead, because a non-gated
    trial is never pre-registered — the right verdict for the wrong reason.)
    Before 2026-09-24 this returned ``None`` here, which ``live_gate_outcome``
    treats as a no-op, so a ``mandatory`` domain with no live gate promoted on
    the canary metric alone.

    ``None`` therefore means only: a LIVE-GATED domain whose verdict could not be
    computed (no DB / any error — fail-soft so the canary loop never crashes on
    the live gate; ``canary_check`` fails closed on it under ``mandatory``).
    """
    from sibyl.autopilot.live_confirmation import (
        LIVE_GATE_DOMAINS,
        deferred_domain_confirmation,
    )

    if (domain or "").lower() not in LIVE_GATE_DOMAINS:
        return deferred_domain_confirmation(
            domain=domain,
            challenger_id=shadow_entry.model_id,
            challenger_version=int(shadow_entry.version),
            config=_live_gate_config(domain_cfg),
        )
    if live_confirmation_fn is None:
        resolved = _resolve_registry_db(registry, db)
        if resolved is None:
            return None
        from sibyl.autopilot.live_confirmation import live_confirmation as _lcfn

        live_confirmation_fn = lambda **kw: _lcfn(resolved, **kw)  # noqa: E731
    try:
        return live_confirmation_fn(
            domain=domain,
            challenger_id=shadow_entry.model_id,
            challenger_version=int(shadow_entry.version),
            config=_live_gate_config(domain_cfg),
            now=now,
        )
    except Exception:  # noqa: BLE001 — the live gate is advisory-first; never crash
        logger.warning(
            "live-gate: live confirmation failed for %s/%s; continuing",
            domain,
            shadow_entry.model_id,
            exc_info=True,
        )
        return None


# ---------------------------------------------------------------------------
# Multiple-testing honesty: cumulative-trials → DSR/PBO n_trials (Task #35)
# ---------------------------------------------------------------------------


def _cumulative_trials_for_domain(domain: str) -> int | None:
    """Best-effort read of the research tournament's cumulative trial count.

    ``TournamentState.cumulative_trials`` is the monotonic count of distinct
    challengers ever registered for ``domain`` (never decremented on prune) —
    i.e. the multiple-testing exposure the eventual winner was implicitly
    selected from. Read straight from the tournament's JSON state via the same
    ``default_state_path(domain)`` the tournament itself uses; this is a pure
    file read with no DB/registry dependency.

    Returns ``None`` when the count is unavailable (no state file yet,
    unreadable, or <= 0) so the caller falls back to the per-gate default.
    NEVER raises — this sits in front of the promotion gate and must never
    crash it, and must never silently substitute 0 (which would *weaken* the
    deflation).
    """
    try:
        from sibyl.research.tournament import TournamentState, default_state_path

        state = TournamentState.load(default_state_path(domain))
        n = int(state.cumulative_trials)
        return n if n > 0 else None
    except Exception:  # noqa: BLE001 — fail-soft: a lookup miss must not crash the gate
        logger.debug("cumulative_trials lookup failed for %s; using per-gate default", domain)
        return None


def _tighten_n_trials_with_cumulative(domain: str, cand_metrics: dict[str, Any]) -> dict[str, Any]:
    """Raise the candidate's DSR/PBO ``n_trials`` to the tournament's cumulative count.

    The walk-forward emits ``n_trials = 1`` (a single head-to-head candidate at
    THIS gate), but selection bias is *cumulative*: every challenger ever
    evaluated for the domain is a trial the surviving candidate was implicitly
    picked from. Threading the tournament's monotonic ``cumulative_trials`` in
    makes the overfitting gate MONOTONICALLY STRICTER as more challengers
    accrue (the "slower to action, higher conviction" direction):

      * higher ``n_trials`` raises the DSR benchmark Sharpe (``sr_zero``), which
        LOWERS the deflated value — harder to clear ``dsr_threshold``; and
      * it promotes PBO from informational to a *hard* gate (PBO only bites at
        ``n_trials > 1``).

    Strictly a TIGHTENING: the result is ``max(cumulative, existing, 1)``, so it
    can only raise ``n_trials``, never lower it (floored at 1 — never 0). Only
    domains that already emit a DSR ``n_trials`` (equities/crypto — the
    DSR-gated domains) are touched; sports/economics/weather carry no Sharpe and
    are returned unchanged. Fail-soft: when the tournament state is unavailable,
    the per-gate default is preserved (see :func:`_cumulative_trials_for_domain`).

    Returns a NEW dict when it tightens (so the caller's audit log records the
    n_trials the gate actually used); otherwise returns ``cand_metrics`` as-is.
    """
    existing_raw = cand_metrics.get("n_trials")
    if existing_raw is None:
        # Domain emits no DSR inputs (no Sharpe) — nothing to deflate.
        return cand_metrics
    existing = int(existing_raw)
    cumulative = _cumulative_trials_for_domain(domain)
    if cumulative is None:
        # Fail-soft: no tournament state → keep the honest per-gate floor.
        return cand_metrics
    tightened = max(cumulative, existing, 1)
    if tightened == existing:
        return cand_metrics
    updated: dict[str, Any] = dict(cand_metrics)
    updated["n_trials"] = float(tightened)
    logger.info(
        "autopilot[%s]: DSR/PBO n_trials %d -> %d (tournament cumulative_trials=%d) "
        "— multiple-testing deflation tightened (Task #35)",
        domain,
        existing,
        tightened,
        cumulative,
    )
    return updated


# ---------------------------------------------------------------------------
# Public API: run_once
# ---------------------------------------------------------------------------


def run_once(
    domain: str,
    config: AutopilotConfig,
    registry: ModelRegistry,
    *,
    train_runner: Any | None = None,
    backtest_runner: Any | None = None,
    audit_path: str | Path | None = None,
    timeout_seconds: int = 21_600,
    now: datetime | None = None,
    db: Any = None,
) -> RetrainOutcome:
    """Train a candidate, evaluate, and (maybe) promote to shadow.

    Args:
        domain: one of the seven Sibyl domains.
        config: autopilot configuration (loaded via ``AutopilotConfig.load``).
        registry: the live model registry — autopilot mutates it.
        train_runner: optional injectable replacement for ``subprocess.run``.
        backtest_runner: optional callable
            ``(domain, model_dir, window_days) -> metrics dict``.
        audit_path: override the default audit-trail path.
        timeout_seconds: training subprocess timeout.
        now: clock override for deterministic tests.
    """
    if domain not in _VALID_DOMAINS:
        msg = f"Unknown domain '{domain}'. Must be one of {_VALID_DOMAINS}"
        raise ValueError(msg)

    now = now or datetime.now(UTC)
    audit = audit_path or config.audit_path
    domain_cfg = config.for_domain(domain)

    prod_entry = registry.get_production(domain)
    pre_known_ids = {e.model_id for e in registry.list_all(domain=domain)}

    outcome = RetrainOutcome(
        domain=domain,
        candidate_model_id=None,
        production_model_id=prod_entry.model_id if prod_entry else None,
        timestamp=now.isoformat(),
        dry_run=config.dry_run,
    )

    if domain_cfg.evaluate_newest:
        # ── Steps 1-2 (eval-newest): skip training; pick the newest model the
        # domain's own retrain cadence already produced (flywheel audit #5 —
        # crypto trains 3-4x/day on-freshness; training a duplicate here just
        # burns compute and the fresh models never reach a gate). ──────────
        cand = _select_newest_candidate(domain, registry)
        if cand is None:
            outcome.decision = "no_candidate"
            outcome.reason = (
                f"evaluate_newest: no fresh (non-prod/shadow/deprecated) "
                f"{domain} model in registry to evaluate"
            )
            _append_audit(
                audit,
                {"event": "autopilot_retrain", "ts": outcome.timestamp, **outcome.to_dict()},
            )
            _log_mlflow(outcome, None, prod_entry)
            return outcome
        cand_id = cand.model_id
    else:
        # ── Step 1: train ──────────────────────────────────────────────
        # Economics is the one domain whose trainer HONORS --output (the
        # sports/crypto trainers name their own models/<domain>_<date> dirs and
        # ignore it), so its candidate must land somewhere DURABLE: a tempdir
        # candidate is wiped on reboot (gmk /tmp is tmpfs), and a PROMOTED
        # tempdir candidate would leave production pointing at a vanished path
        # (P0-2). The dated dir doubles as the registry model_id. It MUST keep
        # the ``_bayesian`` family token: ``_scan_bayesian_model`` infers the
        # domain by splitting on ``"_bayesian"`` — a bare ``economics_<ts>``
        # would register as domain "unknown" and ``_detect_new_model_id``
        # (which filters by domain) would never find it.
        if domain == "economics":
            output_dir = Path("models") / f"economics_bayesian_{now:%Y%m%d_%H%M}"
        else:
            output_dir = (
                Path(tempfile.gettempdir()) / f"sibyl_autopilot_{domain}_{int(now.timestamp())}"
            )
        # Use the config-driven per-domain cap when set; ``None`` (key omitted)
        # inherits the timeout_seconds kwarg, kept for test/script callers that
        # pre-date the config field and pass their own budget. The check is
        # ``is not None``, NOT ``or`` — the loader already rejects 0/negatives,
        # and an ``or`` would additionally treat any future falsy-but-valid
        # value as "unset". Without a cap the heavy trainers (equities CPCV,
        # economics R/Stan MCMC) each claimed up to 6h, which trips the 12h
        # systemd TimeoutStartSec (OPS #2967).
        effective_train_timeout = (
            domain_cfg.train_timeout_seconds
            if domain_cfg.train_timeout_seconds is not None
            else timeout_seconds
        )
        train_result = _run_training_subprocess(
            domain,
            output_dir,
            timeout_seconds=effective_train_timeout,
            runner=train_runner,
        )
        if train_result.returncode != 0:
            outcome.decision = "train_failed"
            outcome.reason = (
                f"Training subprocess returned rc={train_result.returncode}: "
                f"{train_result.stderr[-200:].strip()}"
            )
            _append_audit(
                audit,
                {
                    "event": "autopilot_retrain",
                    "ts": outcome.timestamp,
                    **outcome.to_dict(),
                },
            )
            _log_mlflow(outcome, None, prod_entry)
            return outcome

        # ── Step 2: discover new model ID ──────────────────────────────
        train_output = (train_result.stdout or "") + "\n" + (train_result.stderr or "")
        detected = _detect_new_model_id(domain, train_output, registry, pre_known_ids)
        if detected is None:
            outcome.decision = "train_failed"
            outcome.reason = "Trainer succeeded but no new model entry found in registry"
            _append_audit(
                audit,
                {
                    "event": "autopilot_retrain",
                    "ts": outcome.timestamp,
                    **outcome.to_dict(),
                },
            )
            _log_mlflow(outcome, None, prod_entry)
            return outcome
        cand_id = detected

    outcome.candidate_model_id = cand_id
    cand_entry = registry.get(cand_id)
    if cand_entry is None:  # defensive — shouldn't hit
        outcome.decision = "train_failed"
        outcome.reason = f"Candidate {cand_id} disappeared from registry mid-flight"
        _append_audit(
            audit,
            {
                "event": "autopilot_retrain",
                "ts": outcome.timestamp,
                **outcome.to_dict(),
            },
        )
        _log_mlflow(outcome, None, prod_entry)
        return outcome

    # ── Step 3: short-circuit if no production ────────────────────
    # Under mandatory an empty slot is NOT filled here: there is no comparison
    # and no live verdict, and "no live verdict → no promote" holds for every
    # domain (operator decision 2026-09-24, option A). The operator bootstraps.
    if prod_entry is None and domain_cfg.live_gate_mode == "mandatory":
        outcome.decision = "no_production_held"
        outcome.reason = (
            f"No existing production model for {domain} and live_gate_mode is "
            f"mandatory: {cand_id} is NOT registered as production (no comparison, "
            f"no live verdict) — operator bootstrap: `sibyl model promote {cand_id}`"
        )
        outcome.cand_metrics = _read_metrics_json(Path(cand_entry.path) / "metrics.json")
        _append_audit(
            audit,
            {
                "event": "autopilot_retrain",
                "ts": outcome.timestamp,
                **outcome.to_dict(),
            },
        )
        _log_mlflow(outcome, cand_entry, None)
        return outcome

    serving_refusal = _weather_serving_interlock(domain) if prod_entry is None else None
    if serving_refusal is not None:
        logger.warning("autopilot retrain: %s held: %s", domain, serving_refusal)
        outcome.decision = "no_production_held"
        outcome.reason = (
            f"No existing production model for {domain}; {cand_id} is NOT registered as "
            f"production: {serving_refusal}"
        )
        outcome.cand_metrics = _read_metrics_json(Path(cand_entry.path) / "metrics.json")
        _append_audit(
            audit,
            {
                "event": "autopilot_retrain",
                "ts": outcome.timestamp,
                **outcome.to_dict(),
            },
        )
        _log_mlflow(outcome, cand_entry, None)
        return outcome

    if prod_entry is None:
        logger.warning(
            "autopilot retrain: %s has no production model — registering %s as "
            "production on no comparison and no live verdict (live_gate_mode=%s)",
            domain,
            cand_id,
            domain_cfg.live_gate_mode,
        )
        outcome.decision = "no_production"
        outcome.reason = (
            f"No existing production model for {domain}; registering "
            f"{cand_id} as production directly"
        )
        outcome.cand_metrics = _read_metrics_json(Path(cand_entry.path) / "metrics.json")
        if not config.dry_run:
            registry.promote(cand_id, "production")
            _restart_serving_after_promotion(domain, dry_run=config.dry_run)
        _append_audit(
            audit,
            {
                "event": "autopilot_retrain",
                "ts": outcome.timestamp,
                **outcome.to_dict(),
            },
        )
        _log_mlflow(outcome, cand_entry, None)
        return outcome

    # ── Step 4: head-to-head walk-forward ─────────────────────────
    try:
        prod_metrics = _run_walk_forward(
            domain=domain,
            model_dir=prod_entry.path,
            backtest_window_days=domain_cfg.backtest_window_days,
            config_runner=backtest_runner,
            backtest_timeout_seconds=domain_cfg.backtest_timeout_seconds,
        )
        cand_metrics = _run_walk_forward(
            domain=domain,
            model_dir=cand_entry.path,
            backtest_window_days=domain_cfg.backtest_window_days,
            config_runner=backtest_runner,
            backtest_timeout_seconds=domain_cfg.backtest_timeout_seconds,
        )
    except TimeoutError as exc:
        # A per-domain budget breach is an operational skip, NOT a metric
        # rejection (the gate never ran on a full backtest). Distinct decision
        # so the audit trail names starved domains and one runaway can't
        # SIGTERM the whole sweep (OPS #2146/#2160). Production is left in
        # place; the candidate stays experimental; retried next weekly run.
        logger.warning("Walk-forward backtest timed out for %s: %s", domain, exc)
        outcome.decision = "backtest_timeout"
        outcome.reason = str(exc)
        _append_audit(
            audit,
            {
                "event": "autopilot_retrain",
                "ts": outcome.timestamp,
                **outcome.to_dict(),
            },
        )
        _log_mlflow(outcome, cand_entry, prod_entry)
        return outcome
    except Exception as exc:  # noqa: BLE001 — backtester failure is recoverable
        logger.exception("Walk-forward backtest failed for %s", domain)
        outcome.decision = "rejected"
        outcome.reason = f"Backtest error: {exc!r}"
        _append_audit(
            audit,
            {
                "event": "autopilot_retrain",
                "ts": outcome.timestamp,
                **outcome.to_dict(),
            },
        )
        _log_mlflow(outcome, cand_entry, prod_entry)
        return outcome

    # ── Multiple-testing honesty (Task #35): tighten the candidate's DSR/PBO
    # n_trials to the research tournament's cumulative trial count for this
    # domain. The walk-forward emits n_trials=1 (one head-to-head candidate at
    # THIS gate), but selection bias is cumulative — every challenger ever
    # tested is a trial the survivor was implicitly picked from. This makes the
    # overfitting gate strictly STRICTER as more challengers accrue (never a
    # loosening; max(cumulative, existing, 1)), and is fail-soft when the
    # tournament state is unavailable. Done BEFORE recording outcome.cand_metrics
    # so the audit log reflects the n_trials the gate actually used.
    cand_metrics = _tighten_n_trials_with_cumulative(domain, cand_metrics)

    outcome.prod_metrics = prod_metrics
    outcome.cand_metrics = cand_metrics

    # ── Step 5: gate decision + registry mutation ─────────────────
    # decide() expects dict[str, float | int | None] | None (invariant)
    # and AutopilotConfig; we pass dict[str, float] and the per-domain
    # _DomainConfig (which is structurally compatible with AutopilotConfig
    # for the fields decide() touches). cast to bridge the typecheck.
    decision = decide(
        cast("dict[str, float | int | None] | None", prod_metrics),
        cast("dict[str, float | int | None] | None", cand_metrics),
        cast("Any", domain_cfg),
        require_overfitting_inputs=domain in _DSR_FAILCLOSED_DOMAINS,
    )
    _apply_offline_gate(domain, cand_entry, decision)  # Phase-2 fail-closed pre-check
    # Fail-closed consumer for the trainer's own PBO verdict (equities). Runs
    # AFTER decide() so it can only ever turn a promote into a rejection.
    _apply_pbo_verdict_gate(domain, cand_metrics, decision)
    outcome.reason = decision.reason
    if decision.promote:
        outcome.decision = "promoted_to_shadow"
        if not config.dry_run:
            # Not a serving tier: with a production model present run_once never writes
            # production or paper_active, so the weather serving interlock (applied above,
            # at the empty-slot registration) has nothing to hold here.
            registry.promote(cand_id, "shadow_production")
            # ADR-021 PR-C: pre-register the live-gate trial the moment the
            # challenger earns shadow_production — freezing the incumbent (=
            # prod_entry) + metric + thresholds so the later live confirmation
            # can't cherry-pick its baseline (anti hypothesis-shopping). Fail-soft.
            _pre_register_shadow_trial(registry, db, domain, cand_entry, prod_entry, domain_cfg)
    else:
        outcome.decision = "rejected"
        if not config.dry_run:
            registry.deprecate(cand_id)

    _append_audit(
        audit,
        {
            "event": "autopilot_retrain",
            "ts": outcome.timestamp,
            "deltas": decision.per_metric_deltas,
            **outcome.to_dict(),
        },
    )
    _log_mlflow(outcome, cand_entry, prod_entry)
    return outcome


# ---------------------------------------------------------------------------
# Public API: canary_check
# ---------------------------------------------------------------------------


def _shadow_age_weeks(entry: ModelEntry, now: datetime) -> float:
    """Age in weeks of a shadow_production model based on registered_at."""
    raw = entry.registered_at or entry.trained_at
    if not raw:
        return 0.0
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return 0.0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return max(0.0, (now - ts).total_seconds() / (7 * 86_400))


def _leaderboard_metric(
    domain: str,
    model_id: str,
    metric: str,
) -> float | None:
    """Per-variant metric from ``data/tournament/leaderboard_latest.json`` by model_id.

    Returns None if the file is missing, no row matches ``(domain, model_id)``,
    or the requested metric isn't carried in the variant rollup. Added 2026-05-23
    because the rec-queue publisher (§1) tags recs with the *variant name* —
    ``compute_attribution`` rolls up by variant, not model_id, so the
    StrategyAttribution lookup below silently misses every tournament row.
    """
    path = Path("data") / "tournament" / "leaderboard_latest.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    for row in data.get("ranking", []):
        if not isinstance(row, dict):
            continue
        if row.get("domain") != domain or row.get("model_id") != model_id:
            continue
        if metric == "sharpe":
            return float(row.get("sharpe_30d", 0.0) or 0.0)
        if metric == "hit_rate":
            n = int(row.get("n_filled", 0) or 0)
            wins = int(row.get("wins_30d", 0) or 0)
            return (wins / n) if n else None
        if metric == "ic":
            # Variant leaderboard doesn't track IC; let the lookup fall through
            # to the static metrics.json so v7-style IC values still surface.
            return None
    return None


def _attribution_proxy_metric(
    domain: str,
    model_id: str,
    canary_metric: str,
) -> float | None:
    """Best-effort per-model rolling metric from leaderboard + rec queue + metrics.json.

    1. Tournament leaderboard rollup (data/tournament/leaderboard_latest.json),
       keyed by (domain, model_id). This is the primary source after the
       2026-05-23 publisher fix — every variant landed in the leaderboard has
       fresh per-model Sharpe and hit-rate.
    2. StrategyAttribution rollup keyed by rec.strategy. Useful for non-
       tournament strategies (put_write, funding_harvest) that publish recs
       under names matching their model_id.
    3. Static models/<id>/metrics.json snapshot (training-time metrics).
    """
    leaderboard = _leaderboard_metric(domain, model_id, canary_metric)
    if leaderboard is not None:
        return leaderboard

    try:
        from sibyl.monitoring.strategy_attribution import compute_attribution

        rollups = compute_attribution()
        s = rollups.get(model_id) or rollups.get(f"{domain}_{model_id}")
        if s is not None:
            if canary_metric == "sharpe":
                return float(s.sharpe_30d)
            if canary_metric == "hit_rate":
                # Approximate hit rate as filled / (filled + rejected) on 30d.
                denom = s.n_filled + s.n_rejected
                return float(s.n_filled) / denom if denom else None
            if canary_metric == "ic":
                # No native IC in attribution — fall through to metrics.json.
                pass
    except Exception:  # noqa: BLE001 — best-effort
        logger.debug("StrategyAttribution lookup failed for %s/%s", domain, model_id)

    metrics_path = Path("models") / model_id / "metrics.json"
    metrics = _read_metrics_json(metrics_path)
    return metrics.get(canary_metric)


#: The archived reason for a data-quality halt inside look-1's window: a FINAL non-decision.
LOOK1_HALT_REASON_CODE = "halted_in_look1_window"


def _look1_outcome(lc: Any) -> str | None:
    """``PASS`` / ``FAIL`` / ``INSUFFICIENT`` when ``lc`` is a single-look domain's LOOK-1
    decision, else ``None`` (before look-1, or a refusal).

    The gate records whether look-1 was reached (``verdict_inputs.look1_reached``). At
    look-1 both floors hold, so an INSUFFICIENT there is FINAL, for one of two causes:
    the bound is undefined or not finite, or a data-quality halt overlaps look-1's
    window. Both are archived: an unarchived halt would let a later edit of the halt
    evidence produce a PASS or FAIL that became the "first" record, a second look.
    """
    from sibyl.autopilot.live_confirmation import INSUFFICIENT, INSUFFICIENT_DATA_QUALITY_HALT

    inputs = (getattr(lc, "paired", None) or {}).get("verdict_inputs") or {}
    if inputs.get("look1_reached") is not True:
        return None
    if lc.passed:
        return "PASS"
    if str(lc.verdict).startswith("fail"):
        return "FAIL"
    if lc.verdict == INSUFFICIENT_DATA_QUALITY_HALT:
        return "INSUFFICIENT"
    if lc.verdict == INSUFFICIENT and lc.delta_ci_low is None:
        return "INSUFFICIENT"
    return None


#: ``research.verdicts.write_verdict``'s statuses. Mirrored, not imported, so a failing
#: import of the archive can never reach the canary's decision (pinned equal by a test).
_LOOK1_INSERTED, _LOOK1_DUPLICATE, _LOOK1_FAILED = "INSERTED", "DUPLICATE", "FAILED"
#: Not a writer status: a dry run writes neither the registry nor the verdict archive (its
#: audit line is still appended), so it cannot know whether its look-1 decision would be
#: the FIRST record. Its report says so; it never claims INSERTED.
_LOOK1_DRY_RUN = "UNKNOWN_DRY_RUN"
#: A dry run's look-1 FAIL: its decision says it is a dry run, and conditional, so no reader
#: of the decision alone (the CLI table, the dashboard's audit feed) takes it for a revoke.
LOOK1_DRY_RUN_REVOKE = "dry_run_revoke_if_first_record"
_LOOK1_DRY_RUN_NOTE = (
    "the archive status is unknown in a dry run (it writes neither the registry nor the "
    "verdict archive); a real run acts on "
    "this look-1 decision only if it is the first record (a FAIL also revokes when its "
    "write is not confirmed), and holds over an existing one"
)


def _archive_look1(
    db: Any,
    domain: str,
    entry: ModelEntry,
    lc: Any,
    outcome: str,
    *,
    registry: Any = None,
    _write: Any = None,
) -> str:
    """Append the LOOK-1 decision to ``research_verdicts``, keyed per trial, and return
    what happened: INSERTED (this is the FIRST record), DUPLICATE (a first record already
    exists, and it stands), or FAILED (the write is not confirmed: whether a record, this
    one or an earlier one, exists is unknown).

    The key names the trial, not the sample (``live_look1:<metric_kind>:<model>:v<n>``),
    and the store is ``ON CONFLICT (idempotency_key) DO NOTHING``, so the FIRST look-1
    record wins: a later canary pass whose look-1 sample drifted (a retroactive ledger
    edit) cannot replace it, and the canary acts only on that first decision. A reader
    holding the first record (the ADR-026 M4 reader) detects the drift; the gate never
    reads the archive (research_verdicts spec §6.1), and neither does this.

    The WHOLE step (the DB resolution from ``registry``, the imports, the reads of the
    verdict, the write) is inside ONE ``try``: any fault is FAILED, logged at ERROR, and
    never reaches the canary's decision on its own.
    """
    try:
        if registry is not None:
            db = _resolve_registry_db(registry, db)
        if _write is None:
            from sibyl.research.verdicts import write_verdict as _write  # noqa: N806
        from sibyl.autopilot.live_confirmation import INSUFFICIENT_DATA_QUALITY_HALT

        paired = getattr(lc, "paired", None) or {}
        inputs = paired.get("verdict_inputs") or {}
        window = inputs.get("window") or [None, None]
        halted = lc.verdict == INSUFFICIENT_DATA_QUALITY_HALT
        result = _write(
            db,
            subject_kind="model",
            subject_id=entry.model_id,
            subject_version=int(entry.version),
            domain=domain,
            definition={"challenger_id": entry.model_id, "metric_kind": lc.metric_kind},
            outcome=outcome,
            stage="live_look1",
            reason_code=LOOK1_HALT_REASON_CODE if halted else str(lc.verdict),
            reason_detail={
                "reason": lc.reason,
                "event_set_sha256": inputs.get("event_set_sha256"),
                "window": window,
                "n_dates": inputs.get("n_dates"),
                "mean_delta": lc.mean_delta,
                "delta_ci_low": lc.delta_ci_low,
                "seed": inputs.get("seed"),
                "predictor_digest": inputs.get("predictor_digest"),
                "spec": inputs.get("spec"),
                "spec_digest": inputs.get("spec_digest"),
                "incumbent": [lc.incumbent_id, lc.incumbent_version],
            },
            bar={"min_n": lc.min_n, "superiority_n": lc.superiority_n},
            evidence_start=window[0],
            evidence_end=window[1],
            n_observations=lc.n_matched,
            idempotency_key=f"live_look1:{lc.metric_kind}:{entry.model_id}:v{int(entry.version)}",
            source="autopilot",
            written_by="auto:canary",
            write_trigger="retrain_loop.py:canary_check",
        )
        status = getattr(result, "status", None)
        if status not in (_LOOK1_INSERTED, _LOOK1_DUPLICATE, _LOOK1_FAILED):
            raise ValueError(f"unexpected archive write status {status!r}")
        return str(status)
    except Exception as exc:  # noqa: BLE001 — every archive fault is FAILED, never a raise
        # getattr: the ERROR itself must not be able to raise out of here. The exception is
        # named in the message too (e.g. the writer's "invalid outcome"), not only in the
        # traceback.
        logger.error(
            "autopilot canary: archiving the look-1 decision %s (%s) for %s %s raised %s: %s",
            getattr(lc, "verdict", "?"),
            outcome,
            domain,
            getattr(entry, "model_id", "?"),
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        return _LOOK1_FAILED


def _look1_not_acted_on(
    domain: str, shadow: ModelEntry, lc: Any, look1: str, status: str, now: datetime
) -> dict[str, Any]:
    """The canary's HOLD for a look-1 outcome it must not act on: a later recompute of an
    already-archived look-1 (DUPLICATE: the first record stands, and a later look never
    re-decides), or a PASS / final INSUFFICIENT whose record could not be written (FAILED:
    not acted on until it is; the next run retries)."""
    if status == _LOOK1_DUPLICATE:
        # A later FAIL against an earlier record is a drift, or a crash between the first
        # archive and its revoke: worth the operator's eye, never an automatic action.
        level = logging.WARNING if look1 == "FAIL" else logging.INFO
        logger.log(
            level,
            "autopilot canary: %s %s look-1 is already archived; this recompute (%s, %s) "
            "takes no action (a later look never re-decides)",
            domain,
            shadow.model_id,
            lc.verdict,
            look1,
        )
        why = (
            f"look-1 was already decided (its first record is archived); this recompute "
            f"({lc.verdict}) takes no action: a later look never re-decides"
        )
    else:
        why = (
            f"look-1 decision {lc.verdict} could not be archived; it is not acted on until "
            "it is, and the next run retries"
        )
    return {
        "decision": "hold",
        "domain": domain,
        "shadow_id": shadow.model_id,
        "source_tier": "shadow_production",
        "shadow_age_weeks": round(_shadow_age_weeks(shadow, now), 3),
        "archive_status": status,
        "reason": f"shadow {shadow.model_id}: {why}",
        "live_confirmation": lc.to_dict(),
    }


def canary_check(
    domain: str,
    config: AutopilotConfig,
    registry: ModelRegistry,
    *,
    audit_path: str | Path | None = None,
    now: datetime | None = None,
    metric_lookup: Any | None = None,
    db: Any = None,
    live_confirmation_fn: Any | None = None,
    _write_verdict: Any = None,
) -> dict[str, Any]:
    """Decide whether a shadow/paper_active model should advance one tier.

    This is the shadow→live recommendation point. ADR-021 PR-C adds the Layer-1
    live-settled confirmation AND-gate on top of the existing canary flow:

    * ``min_shadow_weeks`` is a wall-clock FLOOR in BOTH modes (no live-eligibility
      before it).
    * In ``advisory`` mode (default) the live verdict is computed, logged, and
      attached to the result, but the promote/hold outcome is UNCHANGED (the canary
      metric comparison still governs).
    * In ``mandatory`` mode the live verdict is a hard AND: the statistical soak
      becomes the primary soak — a candidate that beats the canary metric is still
      held unless Layer 1 passes (enough live-settled rebalances clearing the bar).

    WS1 PR-2 (paper actuation) adds the ``paper_active`` waypoint, ADDITIVELY —
    at most ONE registry mutation per run (per LANE, for a single-look domain: see
    below), in priority order:

    1. An existing ``paper_active`` model is graduated-or-demoted FIRST: an
       explicit ``fail_*`` live verdict demotes it to ``deprecated`` — always
       (a confirm-refuted model is done; demoting back to shadow invited
       advance→demote oscillation and could clobber a newer challenger);
       otherwise it is the SOURCE for the legacy Layer-0+1 graduation below.
       ``insufficient_*`` never demotes (a data gap is not evidence of
       degradation — fail-closed in the KEEP direction).
    2. With no paper_active, a ``shadow_production`` model whose live confirm
       PASSES advances to ``paper_active`` (Edge A) and stops there this run —
       a confirmed candidate dwells at least one canary period in paper_active
       before it can graduate. Verdict-driven: domains whose paired confirm is
       deferred (``insufficient_deferred_domain`` — every domain outside
       ``LIVE_GATE_DOMAINS``) never fire Edge A. Under ``advisory`` they keep
       the legacy canary decision (the deferral is annotated, non-binding);
       under ``mandatory`` they HOLD — no live verdict, no promote, for every
       domain (operator decision 2026-09-24, option A).

    A SINGLE-LOOK domain (``live_confirmation.SINGLE_LOOK_DOMAINS``: weather) decides
    once, at a pre-registered look-1, and is DISPATCHED to
    :func:`sibyl.autopilot.single_look_canary.single_look_canary` before anything below
    runs (RSI S3, design v3.2.1 §3). Its two lanes (the paper_active θ, then the shadow θ)
    run on every run, act on the FIRST DURABLE look-1 decision
    (``look1_decisions.read_first``), and move tiers only by conditional
    ``ModelRegistry.transition``: at most one mutation per LANE. No automatic production
    write exists for it, in any mode. Its result carries one dict per lane
    (``"paper_active"``, ``"shadow"``) under summary top-level keys.

    An EMPTY production slot is filled by the canary only under ``advisory``
    (with a WARNING: no comparison, no live verdict). Under ``mandatory`` the
    canary holds and names the operator bootstrap, ``sibyl model promote``.

    The human ``/promote_from_shadow`` sign-off is unchanged — this gate informs it.

    Args:
        domain: which domain to evaluate.
        config: autopilot config.
        registry: live model registry (mutated on promote).
        audit_path: override default audit trail.
        now: clock override.
        metric_lookup: injectable callable
            ``(domain, model_id, metric_name) -> float | None``.
        db: explicit DB handle for the live gate (else resolved from a PG-backed
            registry; a JSON-backed registry skips the live gate).
        live_confirmation_fn: injectable Layer-1 callable for tests
            ``(*, domain, challenger_id, challenger_version, config) -> LiveConfirmation``.
        _write_verdict: test seam for the look-1 archive write
            (``research.verdicts.write_verdict``'s signature and tri-state result).

    Returns:
        Dict with keys ``decision`` (one of "promoted", "hold", "no_shadow",
        "paper_active_advanced", "paper_active_demoted", "shadow_revoked", and a dry run's
        look-1 FAIL, ``LOOK1_DRY_RUN_REVOKE``), ``shadow_id`` (the SOURCE model —
        paper_active when one exists), ``source_tier``, ``shadow_age_weeks``, ``reason``,
        (when the live gate ran) ``live_confirmation`` + ``live_gate_mode``, and
        ``archive_status`` on these exits only: a look-1 revoke (INSERTED, FAILED, or
        UNKNOWN_DRY_RUN), a look-1 hold (DUPLICATE, or FAILED on a non-FAIL), and any exit a
        dry run's look-1 PASS or INSUFFICIENT falls through to (UNKNOWN_DRY_RUN). A REAL run's
        look-1 PASS or INSUFFICIENT that falls through (INSERTED) carries none.
    """
    if domain not in _VALID_DOMAINS:
        msg = f"Unknown domain '{domain}'"
        raise ValueError(msg)

    now = now or datetime.now(UTC)
    audit = audit_path or config.audit_path
    from sibyl.autopilot import live_confirmation as _lc_mod

    # RSI S3 (design v3.2.1 §3): a single-look domain is a DISPATCH, not a splice. Both of
    # its lanes run on every run, act on the first durable look-1 decision, and move tiers
    # only by conditional transition; none of the generic flow below runs for it.
    if domain in _lc_mod.SINGLE_LOOK_DOMAINS and domain in _lc_mod.LIVE_GATE_DOMAINS:
        from sibyl.autopilot.single_look_canary import single_look_canary

        return single_look_canary(
            domain,
            config,
            registry,
            now=now,
            audit_path=audit,
            db=db,
            live_confirmation_fn=live_confirmation_fn,
        )
    domain_cfg = config.for_domain(domain)
    metric_lookup = metric_lookup or _attribution_proxy_metric
    # A dry run's look-1 PASS or final INSUFFICIENT falls through to the rest of the canary
    # (the first-record path, previewed). Every later exit then says so: the archive status
    # is unknown, and a real run acts on it only if it is the first record.
    dry_run_look1: str | None = None

    def _emit(result: dict[str, Any]) -> dict[str, Any]:
        if dry_run_look1 is not None:
            result["archive_status"] = _LOOK1_DRY_RUN
            result["reason"] = (
                f"[dry run; look-1 {dry_run_look1}] {result.get('reason', '')}; "
                f"{_LOOK1_DRY_RUN_NOTE}"
            )
        _append_audit(audit, {"event": "autopilot_canary", "ts": now.isoformat(), **result})
        return result

    shadow = registry.get_shadow_production(domain)
    paper_active = registry.get_paper_active(domain)  # WS1 pure reader — None if absent

    # WS1 PR-2 priority 1: an in-soak paper_active model is graduated-or-demoted
    # BEFORE any new shadow advance (one registry mutation per run).
    precomputed_lc = None
    if paper_active is not None:
        precomputed_lc = _compute_live_confirmation(
            registry, db, domain, paper_active, domain_cfg, live_confirmation_fn, now=now
        )
        if (
            precomputed_lc is not None
            and not precomputed_lc.passed
            and str(precomputed_lc.verdict).startswith("fail")
        ):
            # Demotion edge: an EXPLICIT fail_* verdict only. insufficient_* is
            # a data gap, not evidence of degradation — it never demotes.
            # Demote to DEPRECATED, always (panel-mandated damping): a model
            # that failed its paired confirm at statistical power is refuted —
            # sending it back to shadow_production invited an
            # advance→demote→advance oscillation on threshold-straddling
            # verdicts, and would clobber a newer challenger holding the slot
            # (promote()'s sweep). The tournament keeps refilling shadow with
            # fresh challengers; a refuted model re-enters only via a fresh
            # challenger cycle.
            if not config.dry_run:
                registry.promote(paper_active.model_id, "deprecated")
            result = {
                "decision": "paper_active_demoted",
                "domain": domain,
                "shadow_id": paper_active.model_id,
                "source_tier": "paper_active",
                "demoted_to": "deprecated",
                "shadow_age_weeks": round(_shadow_age_weeks(paper_active, now), 3),
                "reason": (
                    f"paper_active {paper_active.model_id} demoted to deprecated: "
                    f"live confirm {precomputed_lc.verdict} — {precomputed_lc.reason}"
                ),
                "live_confirmation": precomputed_lc.to_dict(),
                "live_gate_mode": domain_cfg.live_gate_mode,
            }
            _append_audit(audit, {"event": "autopilot_canary", "ts": now.isoformat(), **result})
            return result
        source = paper_active
        source_tier = "paper_active"
    elif shadow is not None:
        from sibyl.autopilot import live_confirmation as lc_mod

        # A single-look domain's verdict is FINAL once look-1 is reached, so it is acted
        # on at first sight, before the soak floor and the canary metric (as the
        # paper_active demotion above is), and ONCE: at the FIRST archived record.
        if domain in lc_mod.SINGLE_LOOK_DOMAINS and domain in lc_mod.LIVE_GATE_DOMAINS:
            precomputed_lc = _compute_live_confirmation(
                registry, db, domain, shadow, domain_cfg, live_confirmation_fn, now=now
            )
            look1 = _look1_outcome(precomputed_lc) if precomputed_lc is not None else None
            status: str | None = None
            if look1 is not None:
                # The archive says whether THIS is the first look-1 record, without ever
                # reading the archive (spec §6.1). The DB is resolved inside its try. A
                # dry run writes no archive row, so that is unknown: it previews the
                # first-record path, and its report says so.
                status = (
                    _LOOK1_DRY_RUN
                    if config.dry_run
                    else _archive_look1(
                        db,
                        domain,
                        shadow,
                        precomputed_lc,
                        look1,
                        registry=registry,
                        _write=_write_verdict,
                    )
                )
                if status == _LOOK1_FAILED:
                    logger.error(
                        "autopilot canary: FAILED to archive the look-1 decision %s (%s) "
                        "for %s %s: %s",
                        precomputed_lc.verdict,
                        look1,
                        domain,
                        shadow.model_id,
                        "revoking anyway (a look-1 FAIL never waits on the archive)"
                        if look1 == "FAIL"
                        else "not acted on until it is archived; the next run retries",
                    )
                if status == _LOOK1_DRY_RUN:
                    logger.info(
                        "autopilot canary [dry run]: %s %s look-1 %s (%s): %s",
                        domain,
                        shadow.model_id,
                        precomputed_lc.verdict,
                        look1,
                        _LOOK1_DRY_RUN_NOTE,
                    )
                    dry_run_look1 = look1
                if status == _LOOK1_DUPLICATE or (status == _LOOK1_FAILED and look1 != "FAIL"):
                    held = _look1_not_acted_on(domain, shadow, precomputed_lc, look1, status, now)
                    held["live_gate_mode"] = domain_cfg.live_gate_mode
                    _append_audit(
                        audit, {"event": "autopilot_canary", "ts": now.isoformat(), **held}
                    )
                    return held
            if look1 == "FAIL":
                # The ADR-026 precedent: a look-1 FAIL revokes. Deprecated, as the
                # paper_active demotion above: the θ re-enters only as a new challenger.
                # On the FIRST record only (INSERTED), or when the archive FAILED (a FAIL
                # never waits on the archive); never on a later recompute (DUPLICATE).
                if not config.dry_run:
                    registry.promote(shadow.model_id, "deprecated")
                reason = (
                    f"shadow {shadow.model_id} revoked to deprecated: its look-1 live "
                    f"confirm is {precomputed_lc.verdict} — {precomputed_lc.reason}"
                )
                if status == _LOOK1_DRY_RUN:
                    reason = f"[dry run] {reason}; {_LOOK1_DRY_RUN_NOTE}"
                result = {
                    "decision": (
                        LOOK1_DRY_RUN_REVOKE if status == _LOOK1_DRY_RUN else "shadow_revoked"
                    ),
                    "domain": domain,
                    "shadow_id": shadow.model_id,
                    "source_tier": "shadow_production",
                    "demoted_to": "deprecated",
                    "shadow_age_weeks": round(_shadow_age_weeks(shadow, now), 3),
                    "archive_status": status,
                    "reason": reason,
                    "live_confirmation": precomputed_lc.to_dict(),
                    "live_gate_mode": domain_cfg.live_gate_mode,
                }
                _append_audit(audit, {"event": "autopilot_canary", "ts": now.isoformat(), **result})
                return result
        source = shadow
        source_tier = "shadow_production"
    else:
        result = {
            "decision": "no_shadow",
            "domain": domain,
            "shadow_id": None,
            "shadow_age_weeks": 0.0,
            "reason": f"No shadow_production or paper_active model for {domain}",
        }
        _append_audit(audit, {"event": "autopilot_canary", "ts": now.isoformat(), **result})
        return result

    age_weeks = _shadow_age_weeks(source, now)
    prod = registry.get_production(domain)

    # min_shadow_weeks is a wall-clock FLOOR in BOTH modes (ADR-021 PR-C): no
    # live-eligibility before it, even if the statistical soak (mandatory mode)
    # would otherwise be satisfied early.
    if age_weeks < domain_cfg.min_shadow_weeks:
        result = {
            "decision": "hold",
            "domain": domain,
            "shadow_id": source.model_id,
            "source_tier": source_tier,
            "production_id": prod.model_id if prod else None,
            "shadow_age_weeks": round(age_weeks, 3),
            "min_required_weeks": domain_cfg.min_shadow_weeks,
            "reason": (
                f"{source_tier} {source.model_id} only {age_weeks:.1f}wk old, "
                f"need >= {domain_cfg.min_shadow_weeks}wk (soak floor)"
            ),
        }
        return _emit(result)

    # Production must exist for a comparison. With none, there is no canary to
    # win and no incumbent for a live paired comparison: under mandatory that is
    # "no live verdict → no promote" (the slot is an operator's to fill); under
    # advisory the legacy bootstrap fill stays, but loudly.
    canary = domain_cfg.canary_metric
    shadow_metric = metric_lookup(domain, source.model_id, canary)
    prod_metric = metric_lookup(domain, prod.model_id, canary) if prod else None

    if prod is None and domain_cfg.live_gate_mode == "mandatory":
        result = {
            "decision": "hold",
            "domain": domain,
            "shadow_id": source.model_id,
            "source_tier": source_tier,
            "production_id": None,
            "shadow_age_weeks": round(age_weeks, 3),
            "live_gate_mode": domain_cfg.live_gate_mode,
            "reason": (
                f"{source_tier} {source.model_id} aged {age_weeks:.1f}wk, but {domain} "
                f"has no production model and live_gate_mode is mandatory: an empty "
                f"slot is not filled with no comparison and no live verdict — "
                f"operator bootstrap: `sibyl model promote {source.model_id}`"
            ),
        }
        return _emit(result)

    # RSI S2': no automatic weather write into a serving tier until the book serves the
    # registry (S3). Checked here once and applied at every serving write below.
    serving_refusal = _weather_serving_interlock(domain)
    if prod is None and serving_refusal is not None:
        logger.warning("autopilot canary: %s held: %s", domain, serving_refusal)
        result = {
            "decision": "hold",
            "domain": domain,
            "shadow_id": source.model_id,
            "source_tier": source_tier,
            "production_id": None,
            "shadow_age_weeks": round(age_weeks, 3),
            "live_gate_mode": domain_cfg.live_gate_mode,
            "reason": (
                f"{source_tier} {source.model_id} aged {age_weeks:.1f}wk and {domain} has "
                f"no production model, but the slot is not filled: {serving_refusal}"
            ),
        }
        return _emit(result)

    if prod is None:
        logger.warning(
            "autopilot canary: %s has no production model — filling the slot with %s %s "
            "on no comparison and no live verdict (live_gate_mode=%s)",
            domain,
            source_tier,
            source.model_id,
            domain_cfg.live_gate_mode,
        )
        if not config.dry_run:
            registry.promote(source.model_id, "production")
        result = {
            "decision": "promoted",
            "domain": domain,
            "shadow_id": source.model_id,
            "source_tier": source_tier,
            "production_id": None,
            "shadow_age_weeks": round(age_weeks, 3),
            "reason": (
                f"{source_tier} {source.model_id} aged {age_weeks:.1f}wk and no "
                f"production exists; promoting directly"
            ),
        }
        return _emit(result)

    # If we have neither metric, hold rather than promote on faith. This runs
    # BEFORE Edge A (panel-mandated): a metricless shadow must hold exactly as
    # legacy did — advancing it on the confirm alone would strand a
    # paper_active model that can never graduate (graduation needs the
    # metric) while blocking the tier for new challengers.
    if shadow_metric is None or prod_metric is None:
        result = {
            "decision": "hold",
            "domain": domain,
            "shadow_id": source.model_id,
            "source_tier": source_tier,
            "production_id": prod.model_id,
            "shadow_age_weeks": round(age_weeks, 3),
            "reason": (
                f"Cannot compare — missing {canary} for "
                f"{'shadow' if shadow_metric is None else 'production'}"
            ),
        }
        return _emit(result)

    # ── WS1 PR-2 Edge A: shadow that self-proved advances to paper_active ───
    # Verdict-driven: deferred/insufficient confirms never fire this, so
    # domains without a paired matcher keep the EXACT legacy flow below. One
    # mutation per run: an advanced shadow stops here and graduates on a
    # later tick (>= one canary period of paper_active dwell).
    if source_tier == "shadow_production":
        if precomputed_lc is None:  # a single-look domain computed it above
            precomputed_lc = _compute_live_confirmation(
                registry, db, domain, source, domain_cfg, live_confirmation_fn, now=now
            )
        if precomputed_lc is not None and precomputed_lc.passed and serving_refusal is not None:
            # The verdict is archived with the hold; the registry does not move.
            logger.warning(
                "autopilot canary: %s %s passed live confirm (%s) but is held: %s",
                domain,
                source.model_id,
                precomputed_lc.verdict,
                serving_refusal,
            )
            result = {
                "decision": "hold",
                "domain": domain,
                "shadow_id": source.model_id,
                "source_tier": source_tier,
                "production_id": prod.model_id,
                "shadow_age_weeks": round(age_weeks, 3),
                "reason": (
                    f"shadow {source.model_id} passed live confirm "
                    f"({precomputed_lc.verdict}) — NOT advanced to paper_active: "
                    f"{serving_refusal}"
                ),
                "live_confirmation": precomputed_lc.to_dict(),
                "live_gate_mode": domain_cfg.live_gate_mode,
            }
            return _emit(result)
        if precomputed_lc is not None and precomputed_lc.passed:
            if not config.dry_run:
                registry.promote(source.model_id, "paper_active")
                # Propagation (P0-4b): paper configs resolve the sentinel ONCE
                # at daemon startup, so an advance reaches the serving path
                # only on the next restart. Fail-soft: the flip is durable.
                _restart_serving_after_promotion(domain, dry_run=config.dry_run)
            result = {
                "decision": "paper_active_advanced",
                "domain": domain,
                "shadow_id": source.model_id,
                "source_tier": source_tier,
                "production_id": prod.model_id,
                "shadow_age_weeks": round(age_weeks, 3),
                "reason": (
                    f"shadow {source.model_id} passed live confirm "
                    f"({precomputed_lc.verdict}) — advanced to paper_active; "
                    f"graduation evaluated next run"
                ),
                "live_confirmation": precomputed_lc.to_dict(),
                "live_gate_mode": domain_cfg.live_gate_mode,
            }
            return _emit(result)

    # ── Layer 0: the canary metric comparison (existing behaviour) ──────────
    canary_beats = shadow_metric > prod_metric
    if canary_beats:
        base_reason = (
            f"{source_tier} {source.model_id} beats production on {canary} "
            f"({shadow_metric:.4f} > {prod_metric:.4f}) after {age_weeks:.1f}wk soak"
        )
    else:
        base_reason = (
            f"{source_tier} {source.model_id} does not beat production on {canary} "
            f"({shadow_metric:.4f} <= {prod_metric:.4f})"
        )

    # ── Layer 1: live-settled confirmation AND-gate (ADR-021 PR-C) ──────────
    # Advisory (default): annotate only. Mandatory: a hard AND that can turn a
    # canary-pass into a hold (the statistical soak as primary soak).
    # Reuse the confirm already computed for the source this run (paper_active
    # priority block / Edge A) — never compute the same verdict twice. A
    # non-passing precomputed_lc reaching here is behavior-identical to the
    # legacy fresh compute: advisory mode NEVER reads the verdict for the
    # promote decision (live_gate_outcome annotates only), and mandatory mode
    # fail-closes on it exactly as before (test-pinned).
    live_conf = (
        precomputed_lc
        if precomputed_lc is not None
        else _compute_live_confirmation(
            registry, db, domain, source, domain_cfg, live_confirmation_fn, now=now
        )
    )
    from sibyl.autopilot.live_confirmation import live_gate_outcome

    promote, annotation = live_gate_outcome(canary_beats, live_conf, domain_cfg.live_gate_mode)
    # Fail-CLOSED under mandatory. ``_compute_live_confirmation`` returns None on a
    # fail-soft error (DB blip / exception in the live-gate computation), and
    # ``live_gate_outcome`` treats lc=None as a NO-OP — correct for advisory, but
    # under *mandatory* a promotion with no live verdict must HOLD, never fall
    # through to a backtest promote. For EVERY domain: this guard used to cover
    # only LIVE_GATE_DOMAINS, which let a mandatory domain with no live gate
    # promote on the canary alone (a non-gated domain now carries a DEFERRED
    # verdict instead of None, so this guard is its second line, not its first).
    if promote and domain_cfg.live_gate_mode == "mandatory" and live_conf is None:
        promote = False
        annotation = (
            "LIVE-GATE BLOCK (mandatory): live confirmation could not be computed "
            "(fail-closed — no promote without a live verdict)"
        )
    if promote and serving_refusal is not None:
        # RSI S2': the canary and the live gate both said promote; the registry still
        # does not move, and the verdict stays on the record with the hold.
        logger.warning("autopilot canary: %s %s held: %s", domain, source.model_id, serving_refusal)
        promote = False
        annotation = f"{annotation}; {serving_refusal}" if annotation else serving_refusal
    reason = f"{base_reason}; {annotation}" if annotation else base_reason

    if promote and not config.dry_run:
        registry.promote(source.model_id, "production")

    result = {
        "decision": "promoted" if promote else "hold",
        "domain": domain,
        "shadow_id": source.model_id,
        "source_tier": source_tier,
        "production_id": prod.model_id,
        "shadow_age_weeks": round(age_weeks, 3),
        "shadow_metric": float(shadow_metric),
        "prod_metric": float(prod_metric),
        "canary_metric": canary,
        "reason": reason,
    }
    if live_conf is not None:
        result["live_confirmation"] = live_conf.to_dict()
        result["live_gate_mode"] = domain_cfg.live_gate_mode
    return _emit(result)


__all__ = [
    "AutopilotConfig",
    "PromotionDecision",
    "RetrainOutcome",
    "canary_check",
    "decide",
    "run_once",
]
