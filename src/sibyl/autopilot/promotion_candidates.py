"""Operator promotion-verdict surface + anti-gaming ledgers (ADR-021 Phase-2 PR-D).

THE POINT
---------
PR-A folded equities into the scoreboard; PR-B built the paired challenger-vs-
incumbent read; PR-C made the live-settled verdict enter the promotion decision
(``promote = Layer0_backtest ∧ Layer1_live``). PR-D makes the HUMAN
``/promote_from_shadow`` sign-off READ that combined picture instead of rubber-
stamping a backtest — and records, immutably, every time an operator promotes
AGAINST a non-passing live verdict.

This module is the read-side assembler (no FastAPI; the portal route is a thin
caller) plus the write-side override-audit helpers (used by the promote CLI):

* :func:`promotion_candidates` — the combined surface. Per shadow-production
  challenger it assembles the BACKTEST layer (canary metric deltas + DSR/PBO from
  the overfitting gate) and the LIVE layer (the PR-C
  :class:`~sibyl.autopilot.live_confirmation.LiveConfirmation`: verdict, paired
  mean_delta + CI, n_matched, n_dropped_universe_mismatch + mismatch fraction,
  low_sample, the FROZEN incumbent + registered_at + frozen thresholds) and a
  HEADLINE verdict (BLOCK / ADVISE-HOLD / ADVISE-READY) + the binding WHY. It also
  returns the public challenger ledger, the override log, and a familywise-error
  heads-up. Read-only — it never promotes.

* :func:`record_operator_override` / :func:`read_operator_overrides` — the
  immutable operator-override audit (migration 045): the promote path writes one
  row whenever an operator overrides a non-passing live verdict with a REQUIRED
  justification, and the surface reads them back.

* :func:`familywise_warning` — a Bonferroni-flavoured heads-up: with N challengers
  under live evaluation at confidence c, ``≈ N·(1−c)`` are expected to pass by
  chance. ADVISORY only (the real cumulative-trials → DSR sequential correction is
  follow-up task #35; this is the cheap warning, not the correction).

HEADLINE VERDICT
----------------
The operator should not rubber-stamp, so each candidate carries a single headline:

* **BLOCK** — the live evidence affirmatively says NO (a FAIL_* verdict: the
  challenger meaningfully degrades, fails the superiority bar, or the comparison
  is untrustworthy from universe mismatch), OR the backtest overfitting gate now
  computes a failing DSR/PBO. Binding reason = whichever bit first.
* **ADVISE-READY** — the live gate PASSED (non-inferiority while early, superiority
  once mature) and nothing blocks. The operator can sign off informed.
* **ADVISE-HOLD** — no decisive live evidence yet (INSUFFICIENT / deferred domain /
  no pre-registration). Not a block, but not ready: promoting here overrides the
  measurement-first caution and is recorded as an override.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from sibyl.autopilot.live_confirmation import (
    FAIL_DEGRADATION,
    FAIL_SUPERIORITY,
    FAIL_UNIVERSE_MISMATCH,
    LiveConfirmation,
    LiveGateConfig,
    live_confirmation,
)
from sibyl.autopilot.overfitting_gate import OverfittingDecision, check_overfitting

if TYPE_CHECKING:
    from sibyl.models.registry import ModelEntry, ModelRegistry

logger = logging.getLogger(__name__)

# ── Headline verdict vocabulary (serialized to the portal) ──────────────────
HEADLINE_BLOCK = "BLOCK"
HEADLINE_ADVISE_HOLD = "ADVISE-HOLD"
HEADLINE_ADVISE_READY = "ADVISE-READY"

# Live verdicts that affirmatively say NO (the live evidence blocks). INSUFFICIENT
# / deferred / no-pre-registration are absence-of-evidence (→ ADVISE-HOLD), not a
# block.
_BLOCK_VERDICTS = frozenset({FAIL_DEGRADATION, FAIL_SUPERIORITY, FAIL_UNIVERSE_MISMATCH})

# Canary backtest metrics surfaced as relative deltas (challenger vs production).
# Equities trainers emit rank IC under both names; both are shown when present.
_CANARY_METRICS: tuple[str, ...] = ("ic", "rank_ic", "sharpe", "hit_rate")

# Outcome a pre-registered trial reached, derived from the challenger's CURRENT
# registry status (so no challenger is silently shopped — every trial shows where
# it landed).
_OUTCOME_BY_STATUS: dict[str, str] = {
    "production": "promoted",
    "shadow_production": "held",
    "candidate": "held",
    "staging": "held",
    "experimental": "archived",
    "deprecated": "archived",
}


class _DbLike(Protocol):
    """The slice of ``SibylDatabase`` this module needs (lets tests inject a fake)."""

    def fetch_one_dict(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> dict[str, Any] | None: ...

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | dict[str, Any] | None = ...
    ) -> tuple[Any, ...] | None: ...


# ── Pure decision helpers ───────────────────────────────────────────────────


def _relative_delta(prod: float, cand: float) -> float:
    """Relative change cand-vs-prod (mirrors ``promotion_gate._relative_delta``)."""
    if prod == 0.0:
        return 1.0 if cand > 0 else (-1.0 if cand < 0 else 0.0)
    return (cand - prod) / abs(prod)


def _iso(ts: Any) -> str | None:
    """Render a timestamp (datetime or already-stringified) to ISO, or None."""
    if ts is None:
        return None
    iso = getattr(ts, "isoformat", None)
    return iso() if callable(iso) else str(ts)


def _coerce_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def backtest_layer(
    prod_metrics: dict[str, Any] | None,
    cand_metrics: dict[str, Any] | None,
) -> dict[str, Any]:
    """Assemble the backtest layer: canary deltas + the DSR/PBO overfitting verdict.

    Canary deltas are the relative (challenger − production) / |production| change
    for each available metric in :data:`_CANARY_METRICS` (informational — the
    challenger already cleared Layer 0 to be shadow). The overfitting gate is run
    on the challenger's stored metrics in DISPLAY mode (``require_dsr_inputs=False``)
    so a missing DSR input shows ``dsr=None`` rather than fabricating a failure; a
    REAL computed DSR/PBO miss flags ``overfit_pass=False`` and feeds the headline.
    """
    prod = prod_metrics or {}
    cand = cand_metrics or {}
    deltas: dict[str, float] = {}
    for metric in _CANARY_METRICS:
        p_val = _coerce_float(prod.get(metric))
        c_val = _coerce_float(cand.get(metric))
        if p_val is None or c_val is None:
            continue
        deltas[metric] = _relative_delta(p_val, c_val)

    overfit: OverfittingDecision = check_overfitting(
        cand_metrics=dict(cand), require_dsr_inputs=False
    )
    return {
        "canary_deltas": deltas,
        "dsr": overfit.dsr,
        "pbo": overfit.pbo,
        "overfit_pass": overfit.pass_,
        "overfit_reason": overfit.reason,
    }


def headline_verdict(
    lc: LiveConfirmation | None,
    backtest: dict[str, Any],
) -> tuple[str, str]:
    """Reduce the combined picture to one headline + the single binding reason.

    Order of precedence (strongest "no" first): a FAIL_* live verdict blocks; a
    real backtest overfitting miss blocks; a PASS_* live verdict advises ready;
    everything else (no decisive live evidence) advises hold.
    """
    if lc is not None and lc.verdict in _BLOCK_VERDICTS:
        return HEADLINE_BLOCK, f"live evidence blocks: {lc.reason}"
    if not backtest.get("overfit_pass", True):
        return HEADLINE_BLOCK, f"backtest overfitting gate blocks: {backtest.get('overfit_reason')}"
    if lc is not None and lc.passed:
        return HEADLINE_ADVISE_READY, f"live gate passed: {lc.reason}"
    if lc is not None:
        return HEADLINE_ADVISE_HOLD, f"no decisive live confirmation yet: {lc.reason}"
    return (
        HEADLINE_ADVISE_HOLD,
        "no live verdict available (live gate not consulted for this domain)",
    )


def is_live_override(lc: LiveConfirmation | None) -> bool:
    """True when promoting now would go AGAINST a measurable, non-passing live verdict.

    A non-passing verdict that the live gate actually computed (``lc is not None``
    and ``not lc.passed``) — BLOCK or INSUFFICIENT — means a sign-off is an override
    that must be justified + recorded. ``lc is None`` (no live gate for the domain)
    is NOT an override: there is no verdict to go against.
    """
    return lc is not None and not lc.passed


def familywise_warning(n_challengers: int, confidence: float) -> dict[str, Any]:
    """Bonferroni-flavoured familywise-error heads-up (ADVISORY, not a correction).

    With ``n_challengers`` hypotheses under live evaluation, each at per-comparison
    confidence ``confidence`` (so per-comparison false-positive rate ``1−confidence``),
    roughly ``n_challengers·(1−confidence)`` are expected to clear the bar by chance.
    This is a heads-up the operator reads alongside the per-candidate verdicts — NOT
    a sequential correction. The real cumulative-trials → DSR correction is the
    follow-up (task #35); deliberately NOT built here.
    """
    n = max(int(n_challengers), 0)
    c = float(confidence)
    per_comparison_alpha = max(0.0, 1.0 - c)
    expected = n * per_comparison_alpha
    return {
        "n_challengers": n,
        "confidence": c,
        "per_comparison_alpha": per_comparison_alpha,
        "expected_false_passes": expected,
        "note": (
            f"≈{expected:.2f} of {n} live-evaluated challenger(s) expected to pass by "
            f"chance at per-comparison confidence {c:.2f}. Advisory Bonferroni heads-up; "
            "the real cumulative-trials→DSR sequential correction is a follow-up "
            "(task #35), not applied here."
        ),
        "advisory": True,
    }


# ── Override audit (migration 045) ──────────────────────────────────────────

_OVERRIDE_INSERT = """
    INSERT INTO operator_override_audit (
        model_id, model_version, domain, live_verdict, live_reason,
        justification, operator
    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
    RETURNING override_id
"""

_OVERRIDE_SELECT = """
    SELECT override_id, model_id, model_version, domain, live_verdict, live_reason,
           justification, operator, overridden_at
    FROM operator_override_audit
    ORDER BY overridden_at DESC, override_id DESC
    LIMIT %s
"""


def _default_operator() -> str:
    """Best-effort operator identity for the audit row."""
    return os.environ.get("SIBYL_OPERATOR") or os.environ.get("USER") or "operator"


def record_operator_override(
    db: _DbLike,
    *,
    model_id: str,
    model_version: int,
    domain: str,
    live_verdict: str,
    justification: str,
    live_reason: str | None = None,
    operator: str | None = None,
) -> int:
    """Record an immutable operator-override row; returns the new ``override_id``.

    Refuses an empty justification (the anti-rubber-stamp invariant — the DB has a
    matching non-empty CHECK, this is the fail-fast app-layer guard). Append-only:
    the row is INSERTed and never updated.
    """
    just = (justification or "").strip()
    if not just:
        raise ValueError("operator override requires a non-empty justification")
    row = db.execute_returning(
        _OVERRIDE_INSERT,
        (
            model_id,
            int(model_version),
            domain,
            live_verdict,
            live_reason,
            just,
            operator or _default_operator(),
        ),
    )
    if row is None:
        raise RuntimeError("operator_override_audit insert returned no row")
    oid = int(row[0])
    logger.info(
        "operator override recorded: id=%d challenger=%s v%s domain=%s live_verdict=%s",
        oid,
        model_id,
        model_version,
        domain,
        live_verdict,
    )
    return oid


def read_operator_overrides(db: _DbLike, *, limit: int = 100) -> list[dict[str, Any]]:
    """Read the most recent operator-override audit rows (newest first)."""
    rows = db.fetch_all_dicts(_OVERRIDE_SELECT, (int(limit),))
    out: list[dict[str, Any]] = []
    for r in rows:
        ts = r.get("overridden_at")
        out.append(
            {
                "override_id": int(r["override_id"]),
                "model_id": r["model_id"],
                "model_version": int(r["model_version"]),
                "domain": r["domain"],
                "live_verdict": r["live_verdict"],
                "live_reason": r.get("live_reason"),
                "justification": r["justification"],
                "operator": r["operator"],
                "overridden_at": _iso(ts),
            }
        )
    return out


# ── Candidate + ledger assembly ─────────────────────────────────────────────


def _live_layer_dict(lc: LiveConfirmation) -> dict[str, Any]:
    """The live-confirmation fields the surface renders (a curated to_dict view)."""
    return {
        "verdict": lc.verdict,
        "stage": lc.stage,
        "passed": lc.passed,
        "pre_registered": lc.pre_registered,
        "incumbent_id": lc.incumbent_id,
        "incumbent_version": lc.incumbent_version,
        "metric_kind": lc.metric_kind,
        "n_matched": lc.n_matched,
        "n_dropped_universe_mismatch": lc.n_dropped_universe_mismatch,
        "mismatch_frac": lc.mismatch_frac,
        "mean_delta": lc.mean_delta,
        "delta_ci_low": lc.delta_ci_low,
        "delta_ci_high": lc.delta_ci_high,
        "low_sample": lc.low_sample,
        "min_n": lc.min_n,
        "superiority_n": lc.superiority_n,
        "reason": lc.reason,
    }


def build_candidate(
    db: _DbLike,
    registry: ModelRegistry,
    shadow: ModelEntry,
    *,
    config: LiveGateConfig | None = None,
) -> dict[str, Any]:
    """Assemble the combined backtest+live picture + headline for one challenger."""
    cfg = config or LiveGateConfig()
    domain = shadow.domain
    prod = registry.get_production(domain)

    bt = backtest_layer(prod.metrics if prod else None, shadow.metrics)

    lc: LiveConfirmation | None = None
    live_error: str | None = None
    try:
        lc = live_confirmation(
            db,
            domain=domain,
            challenger_id=shadow.model_id,
            challenger_version=int(shadow.version),
            config=cfg,
        )
    except Exception as exc:  # noqa: BLE001 — surface, never crash the surface
        live_error = str(exc)
        logger.warning("live_confirmation failed for %s (%s): %s", shadow.model_id, domain, exc)

    headline, why = headline_verdict(lc, bt)

    return {
        "domain": domain,
        "model_id": shadow.model_id,
        "model_version": int(shadow.version),
        "incumbent_id": prod.model_id if prod else None,
        "incumbent_version": int(prod.version) if prod else None,
        "headline": headline,
        "why": why,
        "is_override": is_live_override(lc),
        "backtest": bt,
        "live": _live_layer_dict(lc) if lc is not None else {"error": live_error},
        "frozen_thresholds": {
            "min_n": (lc.min_n if lc is not None else cfg.min_n),
            "superiority_n": (lc.superiority_n if lc is not None else cfg.superiority_n),
            "epsilon_degradation": cfg.epsilon_degradation,
            "margin": cfg.margin,
            "max_mismatch_frac": cfg.max_mismatch_frac,
            "confidence": cfg.confidence,
        },
    }


_TRIAL_SELECT = """
    SELECT model_id, model_version, domain, metric_kind, min_n, superiority_n,
           epsilon_degradation, margin, max_mismatch_frac, incumbent_id,
           incumbent_version, registered_at
    FROM promotion_trial_registry
    ORDER BY registered_at DESC, trial_id DESC
"""


def build_ledger(db: _DbLike, registry: ModelRegistry) -> list[dict[str, Any]]:
    """Public challenger ledger: every pre-registered trial + its current outcome.

    One row per ``promotion_trial_registry`` entry, joined to the challenger's
    CURRENT registry status to derive the outcome (promoted / held / archived). So
    no challenger is silently shopped — every trial that was ever pre-registered
    shows where it landed and against which frozen incumbent.
    """
    try:
        rows = db.fetch_all_dicts(_TRIAL_SELECT)
    except Exception as exc:  # noqa: BLE001
        logger.warning("challenger ledger read failed: %s", exc)
        return []

    ledger: list[dict[str, Any]] = []
    for r in rows:
        model_id = r["model_id"]
        try:
            entry = registry.get(model_id)
        except Exception:  # noqa: BLE001 — a missing/dirty registry row must not blank the ledger
            entry = None
        status = entry.status if entry is not None else None
        outcome = _OUTCOME_BY_STATUS.get(status or "", "unknown")
        ts = r.get("registered_at")
        ledger.append(
            {
                "model_id": model_id,
                "model_version": int(r["model_version"]),
                "domain": r["domain"],
                "metric_kind": r["metric_kind"],
                "incumbent_id": r["incumbent_id"],
                "incumbent_version": int(r["incumbent_version"]),
                "current_status": status,
                "outcome": outcome,
                "registered_at": _iso(ts),
                "frozen_thresholds": {
                    "min_n": int(r["min_n"]),
                    "superiority_n": int(r["superiority_n"]),
                    "epsilon_degradation": float(r["epsilon_degradation"]),
                    "margin": float(r["margin"]),
                    "max_mismatch_frac": float(r["max_mismatch_frac"]),
                },
            }
        )
    return ledger


# ── Two-stage-gate panel (every pre-registered trial + live verdict) ────────

_GATE_TRIAL_SELECT = """
    SELECT trial_id, model_id, model_version, domain, metric_kind, min_n,
           superiority_n, epsilon_degradation, margin, max_mismatch_frac,
           incumbent_id, incumbent_version, registered_at
    FROM promotion_trial_registry
    ORDER BY registered_at DESC, trial_id DESC
"""


def build_gate_trials(
    db: _DbLike,
    *,
    config: LiveGateConfig | None = None,
) -> list[dict[str, Any]]:
    """Two-stage-gate rows: every pre-registered trial + its CURRENT live verdict.

    ``promotion_trial_registry`` (migration 044) deliberately has NO status/verdict
    column — the table freezes the trial (incumbent + metric + thresholds); the
    Layer-1 verdict is always computed on read via
    :func:`~sibyl.autopilot.live_confirmation.live_confirmation` so it reflects
    the live-settled evidence as of now.

    Per-trial fail-soft: a broken verdict computation degrades THAT row's
    ``live`` block to ``{"error": ...}`` — one broken trial never blanks the list.
    """
    cfg = config or LiveGateConfig()
    rows = db.fetch_all_dicts(_GATE_TRIAL_SELECT)

    trials: list[dict[str, Any]] = []
    for r in rows:
        live: dict[str, Any]
        try:
            lc = live_confirmation(
                db,
                domain=str(r["domain"]),
                challenger_id=str(r["model_id"]),
                challenger_version=int(r["model_version"]),
                config=cfg,
            )
            live = {
                "decision": lc.verdict,
                "stage": lc.stage,
                "passed": lc.passed,
                "n_matched": lc.n_matched,
                "delta": lc.mean_delta,
                "ci": [lc.delta_ci_low, lc.delta_ci_high],
                "mismatch_frac": lc.mismatch_frac,
                "low_sample": lc.low_sample,
                "metric_kind": lc.metric_kind,
                "reason": lc.reason,
            }
        except Exception as exc:  # noqa: BLE001 — per-trial isolation
            logger.warning(
                "promotion-gates: live verdict failed for %s v%s (%s): %s",
                r.get("model_id"),
                r.get("model_version"),
                r.get("domain"),
                exc,
            )
            live = {"error": str(exc)}

        trials.append(
            {
                "trial_id": int(r["trial_id"]) if r.get("trial_id") is not None else None,
                "model_id": r["model_id"],
                "model_version": int(r["model_version"]),
                "domain": r["domain"],
                "metric_kind": r["metric_kind"],
                "incumbent_id": r["incumbent_id"],
                "incumbent_version": int(r["incumbent_version"]),
                "registered_at": _iso(r.get("registered_at")),
                "frozen_thresholds": {
                    "min_n": int(r["min_n"]),
                    "superiority_n": int(r["superiority_n"]),
                    "epsilon_degradation": float(r["epsilon_degradation"]),
                    "margin": float(r["margin"]),
                    "max_mismatch_frac": float(r["max_mismatch_frac"]),
                },
                "live": live,
            }
        )
    return trials


def promotion_gates(
    db: _DbLike | None = None,
    *,
    config: LiveGateConfig | None = None,
) -> dict[str, Any]:
    """The two-stage-gate panel payload: ``{trials, count, generated_at}``.

    One row per pre-registered ``promotion_trial_registry`` trial with the FROZEN
    thresholds/incumbent + the live verdict computed on read. Read-only, never
    promotes; a registry-read failure soft-fails to ``{trials: [], error}``.
    """
    if db is None:
        from sibyl.db import get_db

        db = get_db()
    try:
        trials = build_gate_trials(db, config=config)
    except Exception as exc:  # noqa: BLE001 — soft-fail the whole panel, never raise
        logger.warning("promotion-gates trial read failed: %s", exc)
        return {
            "trials": [],
            "count": 0,
            "error": str(exc),
            "generated_at": datetime.now(UTC).isoformat(),
        }
    return {
        "trials": trials,
        "count": len(trials),
        "generated_at": datetime.now(UTC).isoformat(),
    }


def promotion_candidates(
    db: _DbLike | None = None,
    registry: ModelRegistry | None = None,
    *,
    config: LiveGateConfig | None = None,
) -> dict[str, Any]:
    """The full operator promotion-verdict surface (read-only).

    Returns ``{candidates, ledger, overrides, familywise, generated_at}``:

    * ``candidates`` — one combined backtest+live picture + headline per current
      shadow-production challenger (the active decision surface).
    * ``ledger`` — every pre-registered trial + its current outcome (the public
      challenger ledger; nothing is silently shopped).
    * ``overrides`` — the immutable operator-override audit log (newest first).
    * ``familywise`` — the advisory Bonferroni heads-up over the N challengers with
      an active live trial.

    Never promotes; never raises — each section soft-fails to an ``error`` key so a
    single broken read doesn't blank the whole page.
    """
    cfg = config or LiveGateConfig()
    if registry is None:
        from sibyl.models.registry import ModelRegistry as _Registry

        registry = _Registry()
    if db is None:
        from sibyl.db import get_db

        db = get_db()

    candidates: list[dict[str, Any]] = []
    try:
        shadows = registry.list_all(status="shadow_production")
    except Exception as exc:  # noqa: BLE001
        logger.warning("shadow-model list failed: %s", exc)
        shadows = []
    for s in shadows:
        try:
            candidates.append(build_candidate(db, registry, s, config=cfg))
        except Exception as exc:  # noqa: BLE001
            logger.warning("build_candidate failed for %s: %s", getattr(s, "model_id", "?"), exc)

    ledger = build_ledger(db, registry)

    try:
        overrides = read_operator_overrides(db, limit=100)
    except Exception as exc:  # noqa: BLE001
        logger.warning("override-audit read failed: %s", exc)
        overrides = []

    # Familywise N = challengers with an ACTIVE live trial (pre-registered).
    n_active = sum(
        1 for c in candidates if isinstance(c.get("live"), dict) and c["live"].get("pre_registered")
    )
    fw = familywise_warning(n_active, cfg.confidence)

    return {
        "candidates": candidates,
        "ledger": ledger,
        "overrides": overrides,
        "familywise": fw,
        "generated_at": datetime.now(UTC).isoformat(),
    }


__all__ = [
    "HEADLINE_ADVISE_HOLD",
    "HEADLINE_ADVISE_READY",
    "HEADLINE_BLOCK",
    "backtest_layer",
    "build_candidate",
    "build_gate_trials",
    "build_ledger",
    "familywise_warning",
    "headline_verdict",
    "is_live_override",
    "promotion_candidates",
    "promotion_gates",
    "read_operator_overrides",
    "record_operator_override",
]
