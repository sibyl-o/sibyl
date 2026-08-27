"""research_verdicts writer — the archive half of a compounding research loop.

Records what was CONCLUDED, when, under what conditions, and against what bar.
Distinct from the on-read verdict in :mod:`sibyl.autopilot.live_confirmation`,
which answers "what is true now" and is correct to recompute; this answers "what
was true then", which must never be recomputed.

Two invariants:

* **Identity is the fingerprint, not the name.** ``subject_id`` is free text
  minted at several writer sites; re-running a failed hypothesis under a new slug
  would otherwise detach it from its history and the archive would accumulate
  rows without accumulating knowledge.
* **Fail-soft.** This is an observability store. A ledger failure logs and
  returns ``None``; it must never be able to break a research cycle. An invalid
  ``outcome`` is the one exception — that is a programming error at the call
  site, not a runtime condition, and is raised.

Containment: this module is gate-isolated by DATABASE ROLE, not by its import
graph — the promotion-gate and DSR runtime roles hold no ``SELECT`` here. The
import-graph test is a tripwire for accidental coupling, not the boundary. See
``docs/superpowers/specs/2026-08-27-research-verdicts-design.md`` §6.1.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from typing import Any

from sibyl.research.regime_label import RegimeVerdict

logger = logging.getLogger(__name__)

VALID_OUTCOMES = frozenset({"PASS", "FAIL", "INSUFFICIENT", "ABANDONED"})

# ``decided_at`` is intentionally ABSENT from this statement: it is the database
# DEFAULT now(). A writer able to supply it could choose which regime cell its
# own verdict lands in, which is the decision-time shopping attack (spec §4.2.1 C).
_INSERT = """
    INSERT INTO research_verdicts (
        subject_kind, subject_id, subject_fingerprint, subject_version, domain,
        trial_id, idempotency_key, outcome, stage, reason_code, reason_detail,
        bar, evidence_start, evidence_end, n_observations,
        regime_label, regime_asof, regime_inputs, regime_inputs_hash,
        regime_taxonomy, build_sha, source, written_by, write_trigger
    )
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT (idempotency_key) DO NOTHING
    RETURNING verdict_id
"""


def subject_fingerprint(
    *, subject_kind: str, domain: str, definition: Mapping[str, Any]
) -> str:
    """Content hash of what a subject IS, deliberately excluding what it is called.

    Order-insensitive: canonical JSON with sorted keys, and sequence values are
    sorted, so an equivalent definition always hashes the same regardless of how
    the caller happened to order it.
    """
    normalised: dict[str, Any] = {}
    for key, value in definition.items():
        if isinstance(value, (list, tuple, set)):
            normalised[key] = sorted(str(v) for v in value)
        elif isinstance(value, Mapping):
            normalised[key] = {str(k): value[k] for k in sorted(value)}
        else:
            normalised[key] = value
    payload = json.dumps(
        {"kind": subject_kind, "domain": domain, "definition": normalised},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def record_verdict(
    db: Any,
    *,
    subject_kind: str,
    subject_id: str,
    domain: str,
    definition: Mapping[str, Any],
    outcome: str,
    stage: str,
    reason_code: str,
    idempotency_key: str,
    source: str,
    written_by: str,
    write_trigger: str,
    regime: RegimeVerdict | None = None,
    subject_version: int | None = None,
    trial_id: int | None = None,
    reason_detail: Mapping[str, Any] | None = None,
    bar: Mapping[str, Any] | None = None,
    evidence_start: Any = None,
    evidence_end: Any = None,
    n_observations: int | None = None,
) -> int | None:
    """Append one terminal verdict. Returns the id, or ``None`` on conflict/failure.

    Raises :class:`ValueError` for an invalid ``outcome`` — a call-site
    programming error that must not be swallowed by the fail-soft path.
    """
    if outcome not in VALID_OUTCOMES:
        raise ValueError(
            f"invalid outcome {outcome!r}; expected one of {sorted(VALID_OUTCOMES)}"
        )

    from sibyl.build import build_sha_pinned

    fingerprint = subject_fingerprint(
        subject_kind=subject_kind, domain=domain, definition=definition
    )
    has_label = bool(regime and regime.label)
    params = (
        subject_kind,
        subject_id,
        fingerprint,
        subject_version,
        domain,
        trial_id,
        idempotency_key,
        outcome,
        stage,
        reason_code,
        json.dumps(dict(reason_detail)) if reason_detail else None,
        json.dumps(dict(bar)) if bar else None,
        evidence_start,
        evidence_end,
        n_observations,
        regime.label if regime else None,
        regime.asof if regime else None,
        json.dumps(regime.inputs) if regime and regime.inputs else None,
        regime.inputs_hash if regime else None,
        # A taxonomy on a NULL-label row would imply a classification that was
        # never actually made.
        regime.taxonomy if has_label else None,
        build_sha_pinned(),
        source,
        written_by,
        write_trigger,
    )
    try:
        row = db.execute_returning(_INSERT, params)
    except Exception:  # noqa: BLE001 — fail-soft by design; never break a cycle
        logger.warning(
            "research_verdicts: write failed for %s/%s (%s)",
            domain,
            subject_id,
            stage,
            exc_info=True,
        )
        return None
    return int(row[0]) if row else None
