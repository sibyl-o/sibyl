"""Procedural playbook store — distilled, self-improving how-to memory.

The declarative analog is :mod:`sibyl.learning.lessons` (``lessons``
table, migration 011). This is its procedural sibling: where a lesson
says *"we learned X"*, a playbook says *"when trigger T fires on
signature S, run these diagnose→fix→verify steps"*. Rows are distilled
by the weekly synthesizer (``scripts/playbook_synthesis.py``) from
successful trajectories and improve during use via
:meth:`PlaybookStore.record_application` + :meth:`recompute_scores`.

Conventions (mirror ``LessonsStore`` so the LanceDB sidecar and CRUD
shape stay identical):

* ``trigger_kind`` ∈ kill_switch|anomaly|drift|retrain|trade.
* ``signature`` is the normalized event key (reuses anomaly dedup-key
  normalization) — the O(1) lookup handle at application sites.
* ``steps`` is an ordered list of ``{phase, text, evidence_ids}``.
* ``detail``-style JSONB columns are schema-on-read.
* ``superseded_by`` self-FK preserves the chain when the synthesizer
  distills a sharper playbook for the same signature; never DELETE.

Everything here is fail-soft and off the trader hot path: PG is ground
truth, the LanceDB mirror is a best-effort accelerator, and a write
failure never propagates to the caller's primary work.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)


#: ADR-021 Phase 0 quarantine (measurement-first flywheel cleanup). The Hermes
#: procedural-memory self-improvement loop has no resolver wired:
#: :meth:`PlaybookStore.record_application` is only ever called with
#: ``status="pending"``, so ``times_succeeded`` stays 0 and ``success_score`` is
#: frozen at 0.0 for *every* row. With a frozen 0.0 score the auto-deprecate
#: sweep would garbage-collect exactly the playbooks that ARE being used (any
#: row reaching ``DEPRECATE_MIN_APPLICATIONS``), so it is quarantined two ways:
#: (1) it is fail-safe — never deprecates while ``MAX(times_succeeded)`` across
#: the whole store is 0 (the resolver is demonstrably not running), and (2) it
#: is gated behind this default-off flag. Flip to ``1`` only once a resolver
#: lands and scores reflect real outcomes. Retrieval→LLM injection (KSI,
#: architect) is unaffected and stays live.
AUTODEPRECATE_ENV = "SIBYL_PLAYBOOK_AUTODEPRECATE"


def _autodeprecate_enabled() -> bool:
    """True only if the operator has opted into auto-deprecation (ADR-021)."""
    return os.environ.get(AUTODEPRECATE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


VALID_TRIGGER_KINDS = frozenset(
    {
        "kill_switch",  # KSI trip resolution playbooks
        "anomaly",  # AnomalyToTicketSubscriber class fixes
        "drift",  # drift-detector response playbooks
        "retrain",  # retrain/promotion procedure playbooks
        "trade",  # advisory regime/signal sizing context (conditioner)
    }
)

VALID_PHASES = frozenset({"diagnose", "fix", "verify"})

#: Auto-deprecate floor: a playbook applied at least this many times with
#: a success_score below :data:`DEPRECATE_SCORE_FLOOR` is deprecated.
DEPRECATE_MIN_APPLICATIONS = 3
DEPRECATE_SCORE_FLOOR = 0.3


@dataclass
class Playbook:
    """A row in the ``playbooks`` table, post-deserialization."""

    id: int
    created_at: datetime
    updated_at: datetime
    trigger_kind: str
    signature: str
    title: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    applies_to: dict[str, Any] = field(default_factory=dict)
    domain: str | None = None
    times_applied: int = 0
    times_succeeded: int = 0
    success_score: float = 0.0
    applications: list[dict[str, Any]] = field(default_factory=list)
    source_trajectory_ids: list[Any] | None = None
    transferable: bool = False
    status: str = "active"
    superseded_by: int | None = None

    @staticmethod
    def _as_json(value: Any, default: Any) -> Any:
        if value is None:
            return default
        if isinstance(value, (dict, list)):
            return value
        return json.loads(value)

    @classmethod
    def from_row(cls, row: tuple[Any, ...]) -> Playbook:
        return cls(
            id=row[0],
            created_at=row[1],
            updated_at=row[2],
            trigger_kind=row[3],
            signature=row[4],
            domain=row[5],
            title=row[6],
            steps=cls._as_json(row[7], []),
            applies_to=cls._as_json(row[8], {}),
            times_applied=row[9],
            times_succeeded=row[10],
            success_score=row[11],
            applications=cls._as_json(row[12], []),
            source_trajectory_ids=cls._as_json(row[13], None),
            transferable=row[14],
            status=row[15],
            superseded_by=row[16],
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe serialization for API responses + SKILL.md export."""
        return {
            "id": self.id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "trigger_kind": self.trigger_kind,
            "signature": self.signature,
            "domain": self.domain,
            "title": self.title,
            "steps": self.steps,
            "applies_to": self.applies_to,
            "times_applied": self.times_applied,
            "times_succeeded": self.times_succeeded,
            "success_score": self.success_score,
            "applications": self.applications,
            "source_trajectory_ids": self.source_trajectory_ids,
            "transferable": self.transferable,
            "status": self.status,
            "superseded_by": self.superseded_by,
        }


_COLUMNS = (
    "id, created_at, updated_at, trigger_kind, signature, domain, title, steps, "
    "applies_to, times_applied, times_succeeded, success_score, applications, "
    "source_trajectory_ids, transferable, status, superseded_by"
)


class PlaybookStore:
    """Thin CRUD wrapper around the ``playbooks`` table."""

    def __init__(self) -> None:
        self._db = get_db()

    def write(
        self,
        *,
        trigger_kind: str,
        signature: str,
        title: str,
        steps: list[dict[str, Any]],
        applies_to: dict[str, Any] | None = None,
        domain: str | None = None,
        source_trajectory_ids: list[Any] | None = None,
        transferable: bool = False,
    ) -> int:
        """Insert a playbook row; return the new id.

        Validates the enums before the DB roundtrip (PG also enforces via
        CHECK). Mirrors into LanceDB best-effort after the PG insert — a
        sidecar failure never propagates.
        """
        if trigger_kind not in VALID_TRIGGER_KINDS:
            raise ValueError(
                f"invalid trigger_kind: {trigger_kind!r} (valid: {sorted(VALID_TRIGGER_KINDS)})"
            )
        if not signature:
            raise ValueError("signature is required")
        if not title:
            raise ValueError("title is required (one-line headline)")
        if not isinstance(steps, list):
            raise TypeError(f"steps must be list, got {type(steps).__name__}")
        for step in steps:
            phase = step.get("phase") if isinstance(step, dict) else None
            if phase not in VALID_PHASES:
                raise ValueError(f"step phase must be in {sorted(VALID_PHASES)}, got {phase!r}")
        applies_to = applies_to or {}

        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO playbooks "
                "(trigger_kind, signature, domain, title, steps, applies_to, "
                " source_trajectory_ids, transferable) "
                "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s) "
                "RETURNING id",
                (
                    trigger_kind,
                    signature,
                    domain,
                    title,
                    json.dumps(steps),
                    json.dumps(applies_to),
                    json.dumps(source_trajectory_ids)
                    if source_trajectory_ids is not None
                    else None,
                    transferable,
                ),
            )
            (playbook_id,) = cur.fetchone()
            logger.info(
                "playbook written: id=%d kind=%s signature=%s domain=%s",
                playbook_id,
                trigger_kind,
                signature,
                domain or "(none)",
            )

        try:
            from sibyl.learning.playbook_vector import index_playbook

            index_playbook(
                playbook_id=int(playbook_id),
                trigger_kind=trigger_kind,
                signature=signature,
                domain=domain,
                title=title,
                steps=steps,
            )
        except Exception as exc:  # noqa: BLE001 — sidecar must never propagate
            logger.debug("playbook_vector index skipped: %s", exc)

        return int(playbook_id)

    def get(self, playbook_id: int) -> Playbook | None:
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM playbooks WHERE id = %s",
                (playbook_id,),
            )
            row = cur.fetchone()
            return Playbook.from_row(row) if row else None

    def list_active(
        self,
        *,
        trigger_kind: str | None = None,
        domain: str | None = None,
        limit: int = 200,
    ) -> list[Playbook]:
        """Return active playbooks (highest success_score first)."""
        clauses = ["status = 'active'", "superseded_by IS NULL"]
        params: list[Any] = []
        if trigger_kind is not None:
            if trigger_kind not in VALID_TRIGGER_KINDS:
                raise ValueError(f"invalid trigger_kind: {trigger_kind!r}")
            clauses.append("trigger_kind = %s")
            params.append(trigger_kind)
        if domain is not None:
            clauses.append("domain = %s")
            params.append(domain)
        where = " AND ".join(clauses)
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM playbooks WHERE {where} "
                "ORDER BY success_score DESC, times_applied DESC, id DESC LIMIT %s",
                (*params, limit),
            )
            return [Playbook.from_row(r) for r in cur.fetchall()]

    def lookup_by_signature(
        self,
        trigger_kind: str,
        signature: str,
        domain: str | None = None,
        *,
        limit: int = 2,
    ) -> list[Playbook]:
        """Top-N active playbooks for an exact signature match.

        The O(1) application-site lookup: KSI, the architect, and the
        conditioner all call this. Ordered by ``success_score`` so the
        best-performing procedure for this class of event surfaces first.
        Returns ``[]`` on no match — application sites must treat an empty
        result as "no extra context" (byte-identical prompt, no
        regression).

        When ``domain`` is given, in-domain playbooks are preferred but a
        signature match in another domain is still returned (the synthesizer
        may distill a domain-agnostic procedure). Cross-domain *transfer*
        of ``transferable`` playbooks is layered on by
        :meth:`lookup_with_bridges` in Phase 5.
        """
        if not signature:
            return []
        if trigger_kind not in VALID_TRIGGER_KINDS:
            raise ValueError(f"invalid trigger_kind: {trigger_kind!r}")
        clauses = [
            "status = 'active'",
            "superseded_by IS NULL",
            "trigger_kind = %s",
            "signature = %s",
        ]
        params: list[Any] = [trigger_kind, signature]
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM playbooks WHERE {' AND '.join(clauses)} "
                "ORDER BY (domain IS NOT DISTINCT FROM %s) DESC, success_score DESC, id DESC "
                "LIMIT %s",
                (*params, domain, limit),
            )
            return [Playbook.from_row(r) for r in cur.fetchall()]

    def record_application(
        self,
        playbook_id: int,
        ref: str,
        status: str = "pending",
    ) -> None:
        """Append an application record + bump counters.

        ``status`` ∈ pending|succeeded|failed. ``pending`` increments
        ``times_applied`` only; ``succeeded`` also increments
        ``times_succeeded``. A later call with the same ``ref`` resolves a
        prior ``pending`` (the synthesizer/eval resolves these once the
        outcome — PR merge, MTTR, conditioning lift — is known).
        """
        if status not in {"pending", "succeeded", "failed"}:
            raise ValueError(f"invalid application status: {status!r}")
        now = datetime.now(UTC).isoformat()
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT applications, times_applied, times_succeeded "
                "FROM playbooks WHERE id = %s FOR UPDATE",
                (playbook_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError(f"playbook {playbook_id} not found")
            apps = Playbook._as_json(row[0], [])
            times_applied = int(row[1])
            times_succeeded = int(row[2])

            existing = next((a for a in apps if a.get("ref") == ref), None)
            if existing is None:
                apps.append({"ref": ref, "status": status, "at": now})
                if status != "pending" or True:  # any new ref counts as an application
                    times_applied += 1
                if status == "succeeded":
                    times_succeeded += 1
            else:
                prev = existing.get("status")
                existing["status"] = status
                existing["at"] = now
                if prev != "succeeded" and status == "succeeded":
                    times_succeeded += 1
                elif prev == "succeeded" and status != "succeeded":
                    times_succeeded = max(0, times_succeeded - 1)

            score = times_succeeded / max(times_applied, 1)
            cur.execute(
                "UPDATE playbooks SET applications = %s::jsonb, times_applied = %s, "
                "times_succeeded = %s, success_score = %s, updated_at = now() WHERE id = %s",
                (json.dumps(apps), times_applied, times_succeeded, score, playbook_id),
            )

    def pending_applications(self) -> list[tuple[int, str, str]]:
        """``(playbook_id, ref, applied_at)`` for every still-pending application.

        The resolver's work queue (2026-08-05): scripts/
        resolve_playbook_applications.py joins these refs (``trip:<id>``) to the
        investigator's packet artifacts and resolves them to succeeded/failed
        once the outcome (PR merge + signature non-recurrence) is knowable.
        """
        out: list[tuple[int, str, str]] = []
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, applications FROM playbooks")
            for pid, apps in cur.fetchall():
                for a in Playbook._as_json(apps, []):
                    if a.get("status") == "pending" and a.get("ref"):
                        out.append((int(pid), str(a["ref"]), str(a.get("at") or "")))
        return out

    def recompute_scores(self, *, auto_deprecate: bool = True) -> dict[str, int]:
        """Recompute ``success_score`` for all rows; optionally deprecate.

        ``success_score = times_succeeded / max(times_applied, 1)``. Always
        rescores. Auto-deprecation is **quarantined** per ADR-021 Phase 0 (see
        :data:`AUTODEPRECATE_ENV`): even with ``auto_deprecate=True`` it only
        runs when (a) the operator has set :data:`AUTODEPRECATE_ENV`, AND (b) the
        fail-safe holds — ``MAX(times_succeeded)`` across the whole store is > 0,
        i.e. a resolver is actually marking applications succeeded. While the
        resolver is idle, every ``success_score`` is a frozen 0.0 and deprecating
        on it would garbage-collect the playbooks that are in active use. When
        enabled and safe, active playbooks with
        ``times_applied >= DEPRECATE_MIN_APPLICATIONS`` and
        ``success_score < DEPRECATE_SCORE_FLOOR`` are marked deprecated (mirrors
        ``auto_deprecate.py`` for lessons). Returns counts.
        """
        rescored = 0
        deprecated = 0
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE playbooks SET success_score = "
                "times_succeeded::real / GREATEST(times_applied, 1), updated_at = now()"
            )
            rescored = cur.rowcount
            if auto_deprecate and _autodeprecate_enabled():
                # Fail-safe: refuse to garbage-collect while the resolver is
                # demonstrably idle (no row has ever been marked succeeded).
                cur.execute("SELECT COALESCE(MAX(times_succeeded), 0) FROM playbooks")
                (max_succeeded,) = cur.fetchone()
                if int(max_succeeded) > 0:
                    cur.execute(
                        "UPDATE playbooks SET status = 'deprecated', updated_at = now() "
                        "WHERE status = 'active' AND times_applied >= %s AND success_score < %s",
                        (DEPRECATE_MIN_APPLICATIONS, DEPRECATE_SCORE_FLOOR),
                    )
                    deprecated = cur.rowcount
                else:
                    logger.warning(
                        "playbook auto-deprecate skipped (fail-safe): MAX(times_succeeded)==0 "
                        "storewide — resolver not running; refusing to deprecate used playbooks"
                    )
        logger.info("playbook recompute_scores: rescored=%d deprecated=%d", rescored, deprecated)
        return {"rescored": rescored, "deprecated": deprecated}

    def supersede(self, old_id: int, new_id: int) -> None:
        """Point ``old_id`` at ``new_id`` (synthesizer distilled a sharper one)."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE playbooks SET superseded_by = %s, status = 'deprecated', "
                "updated_at = now() WHERE id = %s AND superseded_by IS NULL",
                (new_id, old_id),
            )
            if cur.rowcount == 0:
                raise RuntimeError(
                    f"cannot supersede playbook {old_id}: not found or already superseded"
                )
            logger.info("playbook %d superseded by %d", old_id, new_id)

    def deprecate(self, playbook_id: int) -> None:
        """Mark a playbook deprecated (operator or auto)."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE playbooks SET status = 'deprecated', updated_at = now() WHERE id = %s",
                (playbook_id,),
            )
            if cur.rowcount == 0:
                raise RuntimeError(f"playbook {playbook_id} not found")

    def lookup_with_bridges(
        self,
        trigger_kind: str,
        signature: str,
        domain: str,
        *,
        limit: int = 2,
    ) -> list[Playbook]:
        """Signature lookup plus cross-domain transfer through enabled bridges.

        In-domain matches first (via :meth:`lookup_by_signature`), then —
        only for bridges whose ``enabled=True`` — ``transferable`` source-domain
        playbooks for the same signature. See :mod:`configs/playbook_bridges`
        and ``docs/runbooks/playbook_transfer.md``. Disabled bridges (the
        default) contribute nothing, so this degrades to a plain in-domain
        lookup until an operator finishes a per-bridge soak.
        """
        from sibyl.learning.playbook_bridges import enabled_source_domains

        results = self.lookup_by_signature(trigger_kind, signature, domain, limit=limit)
        if len(results) >= limit:
            return results
        seen = {p.id for p in results}
        for source_domain in enabled_source_domains(domain):
            clauses = [
                "status = 'active'",
                "superseded_by IS NULL",
                "trigger_kind = %s",
                "signature = %s",
                "domain = %s",
                "transferable = true",
            ]
            with self._db.get_connection() as conn, conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM playbooks WHERE {' AND '.join(clauses)} "
                    "ORDER BY success_score DESC, id DESC LIMIT %s",
                    (trigger_kind, signature, source_domain, limit),
                )
                for r in cur.fetchall():
                    pb = Playbook.from_row(r)
                    if pb.id not in seen:
                        results.append(pb)
                        seen.add(pb.id)
                    if len(results) >= limit:
                        return results
        return results


def lookup_by_signature(
    trigger_kind: str,
    signature: str,
    domain: str | None = None,
    *,
    limit: int = 2,
) -> list[dict[str, Any]]:
    """Module-level fail-soft wrapper for application sites (KSI, architect).

    Returns dict-form so callers don't import the Playbook class, and an
    empty list on any failure (no PG, table missing) — the injection is
    informational, never load-bearing.

    When PG holds no distilled playbook for the signature (empty result *or* a
    PG error), fall back to the version-controlled curated baseline in
    :mod:`sibyl.learning.curated_playbooks`. This closes the
    ``kill_switch_no_playbook`` gap for trip classes that are well-understood but
    structurally un-distillable (the structural mitigation shipped, the deeper
    fix is operator-gated) — e.g. crypto ``drawdown`` scalar-bracket
    over-concentration. A real distilled playbook always wins because the
    fallback only fires when PG returns nothing.
    """
    rows: list[dict[str, Any]] = []
    try:
        store = PlaybookStore()
        rows = [
            p.to_dict()
            for p in store.lookup_by_signature(trigger_kind, signature, domain, limit=limit)
        ]
    except Exception:
        logger.debug(
            "playbook lookup_by_signature failed kind=%r signature=%r",
            trigger_kind,
            signature,
            exc_info=True,
        )
    if rows:
        return rows
    from sibyl.learning.curated_playbooks import curated_lookup

    return curated_lookup(trigger_kind, signature, domain, limit=limit)
