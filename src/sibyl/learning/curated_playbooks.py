"""Curated baseline playbooks — standing how-to memory for known trip classes.

The :mod:`sibyl.learning.playbook_store` is normally populated by the weekly
synthesizer (``scripts/playbook_synthesis.py``), which distills playbooks from
*resolved* trajectories. Some failure classes have **no resolved trajectory to
distill from**: the structural mitigation has shipped but the deeper fix is an
operator-gated follow-up that can't be auto-drafted, so no "successful
resolution" ever lands. For those signatures the synthesizer can never produce a
playbook, and the kill-switch investigator keeps re-emitting
``kill_switch_no_playbook`` gap tickets for the same well-understood trip (the
``kill_switch_no_playbook`` → OPS_TICKET → dispatch loop, e.g. OPS #1956 /
crypto ``drawdown`` / trip 1050).

This module is the curated complement: human-authored baseline playbooks for
those signatures, version-controlled here and surfaced as a **fallback** by the
module-level :func:`sibyl.learning.playbook_store.lookup_by_signature` when PG
holds no distilled playbook for the signature.

Design invariants (why this is fail-soft and self-correcting):

* **No PG ``id``** — curated entries are static dicts, never inserted as rows, so
  they are never application-scored (``_record_playbook_applications`` skips an
  entry whose ``id`` is ``None``) and never auto-deprecated. A curated baseline
  documenting an *open* follow-up therefore can't drift toward the deprecation
  floor the way a real, pending-only PG row would.
* **PG wins** — the fallback fires only when PG returns nothing, so a real
  distilled playbook (once the synthesizer can make one) always takes
  precedence; the curated entry quietly steps aside.
* **Read shape matches** ``Playbook.to_dict()`` minus the id/counter columns, so
  consumers (KSI ``_render_playbooks``, conditioner ``_format_playbooks``) render
  curated entries with their existing ``.get(..., default)`` accessors.

Extend :data:`CURATED_PLAYBOOKS` when a recurring trip class is well-understood
but structurally un-distillable. Keep entries grounded in code anchors and the
matching ``memory``/runbook so the injected context stays actionable.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["CURATED_PLAYBOOKS", "curated_lookup"]


#: Curated baseline playbooks. Each entry mirrors the read shape of
#: :meth:`sibyl.learning.playbook_store.Playbook.to_dict` minus ``id`` and the
#: empirical counters (``times_applied`` / ``times_succeeded`` / ``success_score``
#: default to 0 at the render sites, which honestly reads as "no track record"
#: for a standing reference rather than "failed").
CURATED_PLAYBOOKS: tuple[dict[str, Any], ...] = (
    {
        "trigger_kind": "kill_switch",
        "signature": "drawdown",
        "domain": "crypto",
        "title": "Crypto drawdown trip — scalar-bracket ladder over-concentration",
        "steps": [
            {
                "phase": "diagnose",
                "text": (
                    "Recurring crypto `drawdown` kill-switch trips are almost always "
                    "scalar-bracket ladder over-concentration, NOT a kill-switch bug. The "
                    "directional strategy sizes each leg of one crypto price event "
                    "independently, so a single event (e.g. KXBTC-26JUN0508) accumulates "
                    "many positively-correlated `no`/`between` legs that mark down "
                    "together. Canonical shape (trip #382 -> OPS #1436): 6-8 legs on one "
                    "BTC/ETH event filled ~55c, marked ~6c, driving a correct ~10% "
                    "drawdown. Confirm by grouping the trip's recent fills on "
                    "scalar_bracket_event_id (sibyl.domains.shared.scalar_bracket) and "
                    "counting distinct legs per event."
                ),
            },
            {
                "phase": "fix",
                "text": (
                    "Structural recurrence is already capped at the risk layer: "
                    "PositionLimits Layer 4c _check_bracket_concentration "
                    "(src/sibyl/risk/position_limits.py) enforces a per-event leg-COUNT "
                    "cap (max_same_expiry_contracts=3) AND an aggregate $-ceiling "
                    "(max_bracket_event_pct=0.10 of bankroll) on one crypto/weather "
                    "scalar-bracket event. Verify both are active for crypto. Do NOT "
                    "loosen the kill switch — the trip was correct. The remaining OPEN "
                    "lever is joint-Kelly sizing: DirectionalStrategy._compute_quantity "
                    "(src/sibyl/trading/directional.py) still sizes each bracket leg "
                    "i.i.d., so the count-cap bounds breadth but not per-leg "
                    "over-sizing. That is an operator-gated strategy change — hand off a "
                    "[needs-human] draft, do not auto-draft it blind."
                ),
            },
            {
                "phase": "verify",
                "text": (
                    "After the trip, confirm no single crypto event holds more than "
                    "max_same_expiry_contracts legs and that aggregate bracket "
                    "cost-basis stays under max_bracket_event_pct of bankroll. If crypto "
                    "`drawdown` trips recur despite Layer 4c, the next lever is "
                    "joint-Kelly sizing of bracket legs (treat all legs of one event as "
                    "ONE exposure unit, per the Kalshi scalar-bracket rule in "
                    ".claude/rules/kalshi-betting.md section 4), not a kill-switch "
                    "threshold change. Full lineage: project_crypto_bracket_concentration "
                    "memory."
                ),
            },
        ],
        "applies_to": {
            "reason": "drawdown",
            "domain": "crypto",
            "class": "scalar_bracket_concentration",
        },
    },
)


def curated_lookup(
    trigger_kind: str,
    signature: str,
    domain: str | None = None,
    *,
    limit: int = 2,
) -> list[dict[str, Any]]:
    """Curated baseline playbooks matching a signature; ``[]`` if none.

    Mirrors the ``(trigger_kind, signature, domain)`` contract of
    :meth:`sibyl.learning.playbook_store.PlaybookStore.lookup_by_signature` so it
    can be a drop-in fallback. ``signature``/``domain`` are normalized the same
    way the kill-switch investigator builds them (lower-cased, stripped). A
    curated entry with ``domain=None`` is domain-agnostic and matches any query;
    a domain-specific entry matches only its own domain (and never an
    unknown-domain query). Returns fresh deep copies so a caller can't mutate the
    module constant. Never raises — the injection is informational, never
    load-bearing.
    """
    try:
        sig = (signature or "").strip().lower()
        if not sig or limit <= 0:
            return []
        dom = (domain or "").strip().lower() or None
        out: list[dict[str, Any]] = []
        for pb in CURATED_PLAYBOOKS:
            if pb.get("trigger_kind") != trigger_kind:
                continue
            if pb.get("signature") != sig:
                continue
            pb_dom = pb.get("domain")
            # Domain-specific curated entries match only their own domain; a
            # domain-agnostic entry (None) matches anything.
            if pb_dom is not None and pb_dom != dom:
                continue
            out.append(copy.deepcopy(pb))
            if len(out) >= limit:
                break
        return out
    except Exception:  # noqa: BLE001 — a curated fallback must never propagate.
        logger.debug(
            "curated_lookup failed kind=%r signature=%r", trigger_kind, signature, exc_info=True
        )
        return []
