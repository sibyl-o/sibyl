"""Operator model — a transparent dialectic of the human in the loop.

Hermes builds a Honcho "dialectic" model of its user across sessions.
Sibyl's operator-facing decisions are the gated shadow→live PROMOTE /
DEPRECATE / GATE sign-offs (ADR-005). This module learns, from the
operator's *own past confirmations and denials*, a transparent profile
of when they approve — so a new PROMOTE request can be annotated with
``predicted_approval`` + a plain-language ``rationale`` that cites the
history ("you've denied 3/4 promotions with corr_vs_v7 > 0.85").

Deliberately simple and explainable (no opaque classifier): per-domain
approval rates plus per-feature confirmed-vs-denied means. **Advisory
only** — it never auto-confirms anything; the operator sign-off in
ADR-005 is preserved. No migration: reads the existing ``chat_actions``
table, caches the fitted profile at ``data/operator_model.json``.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Operator-decision kinds we learn from.
LEARNED_KINDS = ("PROMOTE", "DEPRECATE", "GATE")

DEFAULT_CACHE_PATH = Path(os.environ.get("SIBYL_OPERATOR_MODEL_PATH", "data/operator_model.json"))


def _numeric_features(payload: dict[str, Any]) -> dict[str, float]:
    """Extract numeric scalar features from a decision payload."""
    out: dict[str, float] = {}
    for k, v in payload.items():
        if k == "domain":
            continue
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            out[k] = float(v)
    return out


class OperatorModel:
    """Learns + applies a transparent operator-approval profile."""

    def __init__(self, *, cache_path: Path | str | None = None) -> None:
        self._cache_path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH
        self._profile: dict[str, Any] | None = None

    # ── data ────────────────────────────────────────────────────────

    def _load_decisions(self) -> list[dict[str, Any]]:
        """Operator-resolved PROMOTE/DEPRECATE/GATE decisions.

        Includes only rows the operator actually decided
        (``status ∈ {confirmed, denied}`` AND ``resolved_by`` set).
        **Excludes** auto-promotions (``consumed_outcome.auto_executed``,
        status ``consumed``) — those are informational, not labels of
        operator preference.
        """
        from sibyl.db import get_db

        rows = get_db().fetch_all(
            """
            SELECT kind, payload, status, resolved_by, consumed_outcome
            FROM chat_actions
            WHERE kind = ANY(%s)
              AND status IN ('confirmed', 'denied')
              AND resolved_by IS NOT NULL
            ORDER BY requested_at DESC
            LIMIT 2000
            """,
            (list(LEARNED_KINDS),),
        )
        decisions: list[dict[str, Any]] = []
        for kind, payload, status, _resolved_by, consumed in rows:
            payload = payload if isinstance(payload, dict) else json.loads(payload or "{}")
            consumed = (
                consumed if consumed is None or isinstance(consumed, dict) else json.loads(consumed)
            )
            if consumed and consumed.get("auto_executed"):
                continue
            decisions.append(
                {
                    "kind": kind,
                    "domain": str(payload.get("domain") or "global"),
                    "approved": status == "confirmed",
                    "features": _numeric_features(payload),
                }
            )
        return decisions

    # ── fit ─────────────────────────────────────────────────────────

    def fit(self, *, write_lesson: bool = False) -> dict[str, Any]:
        """Build + cache the approval profile. Returns it.

        Fail-soft on the lesson write; the profile cache is the
        load-bearing artifact.
        """
        try:
            decisions = self._load_decisions()
        except Exception as exc:  # noqa: BLE001
            logger.warning("operator_model: load decisions failed: %s", exc)
            decisions = []

        by_domain: dict[str, Any] = {}
        domains = {d["domain"] for d in decisions} | {"global"}
        for domain in domains:
            subset = (
                decisions if domain == "global" else [d for d in decisions if d["domain"] == domain]
            )
            by_domain[domain] = self._fit_one(subset)

        profile = {
            "fitted_at": datetime.now(UTC).isoformat(),
            "n_decisions": len(decisions),
            "by_domain": by_domain,
        }
        self._profile = profile
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_text(json.dumps(profile, indent=2))
        except OSError as exc:
            logger.warning("operator_model: cache write failed: %s", exc)

        if write_lesson and decisions:
            self._write_lesson(profile)
        return profile

    @staticmethod
    def _fit_one(decisions: list[dict[str, Any]]) -> dict[str, Any]:
        """Approval rate + per-feature confirmed/denied means for a cohort."""
        n = len(decisions)
        n_conf = sum(1 for d in decisions if d["approved"])
        n_den = n - n_conf
        approval_rate = (n_conf / n) if n else 0.5

        feat_names: set[str] = set()
        for d in decisions:
            feat_names |= set(d["features"])
        features: dict[str, Any] = {}
        for name in feat_names:
            conf_vals = [
                d["features"][name] for d in decisions if d["approved"] and name in d["features"]
            ]
            den_vals = [
                d["features"][name]
                for d in decisions
                if not d["approved"] and name in d["features"]
            ]
            features[name] = {
                "mean_confirmed": (sum(conf_vals) / len(conf_vals)) if conf_vals else None,
                "mean_denied": (sum(den_vals) / len(den_vals)) if den_vals else None,
                "n_confirmed": len(conf_vals),
                "n_denied": len(den_vals),
            }
        return {
            "approval_rate": approval_rate,
            "n_confirmed": n_conf,
            "n_denied": n_den,
            "features": features,
        }

    # ── predict ───────────────────────────────────────────────────────

    def _ensure_profile(self) -> dict[str, Any]:
        if self._profile is not None:
            return self._profile
        if self._cache_path.is_file():
            try:
                self._profile = json.loads(self._cache_path.read_text())
                return self._profile
            except (OSError, ValueError):
                pass
        return self.fit()

    def predict_approval(self, payload: dict[str, Any]) -> tuple[float, str]:
        """Return ``(prob, rationale)`` for a pending PROMOTE/DEPRECATE/GATE.

        Transparent: starts from the domain's historical approval rate and
        nudges toward the most-discriminative feature's confirmed/denied
        pattern, citing the history in plain language. Advisory only.
        """
        profile = self._ensure_profile()
        by_domain = profile.get("by_domain", {})
        domain = str(payload.get("domain") or "global")
        dom = by_domain.get(domain) or by_domain.get("global") or {}

        n_dom = dom.get("n_confirmed", 0) + dom.get("n_denied", 0)
        if not n_dom:
            return 0.5, "No prior operator decisions on record — no signal."

        base = float(dom.get("approval_rate", 0.5))
        features = _numeric_features(payload)
        dom_features = dom.get("features", {})

        # Pick the most discriminative feature present in this request.
        best_name: str | None = None
        best_sep = 0.0
        for name, val in features.items():
            stats = dom_features.get(name)
            if not stats:
                continue
            mc, md = stats.get("mean_confirmed"), stats.get("mean_denied")
            if mc is None or md is None:
                continue
            sep = abs(mc - md)
            if sep > best_sep:
                best_sep, best_name = sep, name

        prob = base
        rationale = (
            f"Operator approved {dom.get('n_confirmed', 0)}/{n_dom} "
            f"{domain} requests historically ({base:.0%} base rate)."
        )
        if best_name is not None:
            stats = dom_features[best_name]
            mc, md = stats["mean_confirmed"], stats["mean_denied"]
            val = features[best_name]
            # Closer to the denied mean ⇒ pull probability down, and vice versa.
            closer_to_denied = abs(val - md) < abs(val - mc)
            if closer_to_denied:
                prob = max(0.05, base - 0.5 * (1.0 - base))
                rationale += (
                    f" This request's {best_name}={val:.3g} sits near the "
                    f"DENIED mean ({md:.3g}) vs the approved mean ({mc:.3g}) "
                    f"→ leaning DENY."
                )
            else:
                prob = min(0.95, base + 0.5 * (1.0 - base))
                rationale += (
                    f" This request's {best_name}={val:.3g} sits near the "
                    f"APPROVED mean ({mc:.3g}) vs the denied mean ({md:.3g}) "
                    f"→ leaning APPROVE."
                )
        return round(prob, 3), rationale

    # ── surfacing ─────────────────────────────────────────────────────

    def summary(self) -> dict[str, Any]:
        """Compact profile summary for the dashboard / MCP tool."""
        profile = self._ensure_profile()
        return {
            "fitted_at": profile.get("fitted_at"),
            "n_decisions": profile.get("n_decisions", 0),
            "by_domain": {
                dom: {
                    "approval_rate": v.get("approval_rate"),
                    "n_confirmed": v.get("n_confirmed"),
                    "n_denied": v.get("n_denied"),
                }
                for dom, v in profile.get("by_domain", {}).items()
            },
        }

    def _write_lesson(self, profile: dict[str, Any]) -> None:
        try:
            from sibyl.learning.lessons import LessonsStore

            LessonsStore().write(
                source="auto:operator_model",
                kind="synthesis",
                summary=f"operator-model refit on {profile['n_decisions']} decisions",
                detail={"by_domain": profile.get("by_domain", {})},
                domain="meta",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("operator_model: lesson write skipped: %s", exc)


def annotate_promotion_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Add ``predicted_approval`` + ``predicted_rationale`` to a payload.

    Fail-soft wrapper for the PROMOTE/DEPRECATE/GATE request site — a
    model failure must never block the operator sign-off. Returns the
    payload (mutated in place) either way.
    """
    try:
        prob, rationale = OperatorModel().predict_approval(payload)
        payload["predicted_approval"] = prob
        payload["predicted_rationale"] = rationale
    except Exception:  # noqa: BLE001
        logger.debug("operator_model: annotate skipped", exc_info=True)
    return payload
