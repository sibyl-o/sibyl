"""Model registry for Sibyl — JSON or PostgreSQL backend.

The backend is selected by the ``backend`` parameter (default from
``SIBYL_REGISTRY_BACKEND`` env var, falling back to ``"json"``).

* ``"json"`` — original file-based storage (atomic ``.tmp`` → ``rename``).
* ``"pg"``   — PostgreSQL via ``sibyl.db.SibylDatabase``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _advisory_key(name: str) -> int:
    """A stable signed 64-bit key for ``pg_advisory_xact_lock``: the same name gives
    the same lock in every process, on every Python (``hash()`` is salted per process)."""
    return int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], "big", signed=True)


@dataclass
class ModelEntry:
    """A single registered model with full metadata and metrics."""

    # Identity
    model_id: str
    domain: str
    version: int
    path: str

    # Status
    status: str  # one of VALID_STATUSES (defined below) — incl. paper_active (WS1)

    # Timestamps
    trained_at: str  # ISO 8601
    registered_at: str  # ISO 8601

    # Training config
    n_features: int
    features: list[str] = field(default_factory=list)
    n_features_original: int | None = None
    assets: list[str] = field(default_factory=list)
    val_year: int | None = None
    n_train: int | None = None
    n_val: int | None = None

    # Metrics
    metrics: dict[str, Any] = field(default_factory=dict)

    # Calibration (crypto-specific)
    platt: dict[str, float] | None = None

    # Feature importance
    feature_importance: dict[str, float] | None = None

    # Hyperparameters
    hyperparams: dict[str, Any] | None = None

    # Model size
    model_size_bytes: int = 0

    # Notes
    description: str = ""
    parent_version: str | None = None

    # Free-form tags. ``dl_expert`` is load-bearing: ADR-005 §5 /
    # adr005_gate.count_dl_experts() counts entries tagged "dl_expert" to gate
    # the DirichletStacker re-enable + deep-hedger NN unfreeze + PPO RL. The
    # counter reads ``tags`` from the JSON, so the field must serialize.
    tags: list[str] = field(default_factory=list)

    # Live-validation stamp (ADR-021). The ``production`` status is only the
    # paper ``@production`` pointer; ``live_validated`` is the durable verdict
    # of the two-stage gate (backtest entry + live-settled confirmation) that a
    # model is worthy of LIVE capital — the sole field ``get_live_production``
    # keys on. Timestamp is stored ISO 8601 like ``trained_at``/``registered_at``;
    # the note carries evidence provenance and, after a revoke, the audit trail.
    live_validated: bool = False
    live_validated_at: str | None = None
    live_validation_note: str | None = None


VALID_STATUSES = {
    "production",
    "shadow_production",
    # `paper_active` (WS1, ADR-021/023 actuation) — the PAPER-ONLY tier
    # STRICTLY BELOW `production`. A `shadow_production` candidate that
    # self-proved via the same-tick paired-comparison confirm is auto-advanced
    # here so the PAPER active-trading surface (`get_paper_active`) can route it
    # WITHOUT any operator step. It is invisible to `get_production` (the sole
    # LIVE reader), so it can NEVER reach real capital. `paper_active → production`
    # stays the existing canary edge; `production → live` stays the manual
    # operator gate (`/promote_from_shadow` + live-pin).
    "paper_active",
    # `candidate` is the autopilot's auto-promotion step between
    # `experimental` and `shadow_production` — passed initial gates,
    # awaiting 4-week shadow soak (ADR-005 §3, ADR-004 §7). The
    # `domains/ingestion_to_model_wiring` audit + multiple registry.json
    # entries (e.g. equities_v9_20260510_fmpfix) treat it as a valid
    # status. Without it here, `sibyl model promote --to-status candidate`
    # raised ValueError while autopilot writes via direct register() were
    # silently bypassing this check.
    "candidate",
    "staging",
    "deprecated",
    "experimental",
    # `failed` — training crashed or metrics catastrophically bad.
    # Per models/CLEANUP_POLICY.md, the registry entry is retained
    # (with `description` or `metrics.failure_reason` documenting why)
    # but the on-disk directory is deletable after 30 days by
    # scripts/cleanup_models.py. Added by Phase B4 of plan
    # 2026-05-18_v17-stack-comprehensive-fix-plan.md when the cleanup
    # script's tests revealed the status was policy-documented but
    # never enum-registered.
    "failed",
}


@dataclass(frozen=True)
class TransitionRecord:
    """One conditional tier transition :meth:`ModelRegistry.transition` made (the
    ``model_registry_transitions`` row, migration 072)."""

    model_id: str
    model_version: int
    domain: str
    from_status: str
    to_status: str
    at: str
    written_by: str
    reason: str | None = None


class _NotDone(Exception):
    """A transition's precondition does not hold: nothing is written (rolled back)."""


class TransitionSideEffectFailed(Exception):
    """A transition's ``then`` write failed inside its transaction: NOTHING is written,
    neither the status nor the log row. Its own type, so a unique violation inside
    ``then`` can never read as a lost race; the cause is chained."""


#: PostgreSQL's unique_violation: a partial unique index caught a concurrent claimant.
_UNIQUE_VIOLATION = "23505"

#: The partial unique indexes of migration 072 that hold a tier (one paper_active per
#: domain, one WEATHER shadow). A 23505 on ONE OF THESE is a concurrent claimant, so
#: ``transition`` answers False; a 23505 on any other constraint (e.g. the transition log's
#: key) is not a lost race, and raises.
_TIER_INDEXES = frozenset(
    {"idx_model_registry_domain_paper_active", "idx_model_registry_weather_shadow"}
)

#: ``transition(require_tier_empty=True)``'s advisory-lock key: this prefix, then
#: ``<domain>:<to>``, hashed (``hashtext``).
_TIER_LOCK_PREFIX = "model_registry_tier:"


class ModelRegistry:
    """Model registry with JSON or PostgreSQL backend.

    Backend selection:
    * ``path`` provided explicitly → JSON backend (backward compat).
    * ``backend="pg"`` or ``SIBYL_REGISTRY_BACKEND=pg`` → PostgreSQL.
    * ``backend="json"`` (default) → original JSON file.

    The ``db`` parameter allows injecting a ``SibylDatabase`` instance
    (useful for tests).  When omitted, ``get_db()`` is called lazily.
    """

    def __init__(
        self,
        path: str | Path = "models/registry.json",
        *,
        backend: str | None = None,
        db: Any = None,
    ) -> None:
        if backend is None:
            backend = os.getenv("SIBYL_REGISTRY_BACKEND", "json")
        self._backend = backend

        # JSON state (always initialised for scan_models_dir / dual-write)
        self._path = Path(path)
        self._entries: dict[str, ModelEntry] = {}

        # PG state
        self._db = db  # lazy via _get_db()

        if self._backend == "json":
            if self._path.exists():
                self._load_json()

    def _get_db(self) -> Any:
        if self._db is None:
            from sibyl.db import get_db

            self._db = get_db()
        return self._db

    # ── Public API ────────────────────────────────────────────────

    def register(self, entry: ModelEntry) -> None:
        """Add or update a model entry.

        Callers that re-register an EXISTING model MUST carry the live-validation
        stamp forward, or the PG upsert's ``DO UPDATE SET`` will wipe it to
        False/None via EXCLUDED. The three safe callers are: scan_models_dir
        (explicitly preserves the stamp), mark_live_validated, and
        revoke_live_validation. A bare ``ModelEntry(model_id=X, …)`` with stamp
        fields at their default False/None values will silently un-validate the
        model. (Restructuring the upsert to omit stamp columns from DO UPDATE SET
        and issue a separate UPDATE in mark/revoke would remove this trap — noted
        as a future clean-up, not done here to keep the change minimal.)
        """
        if entry.status not in VALID_STATUSES:
            msg = f"Invalid status '{entry.status}'. Valid: {VALID_STATUSES}"
            raise ValueError(msg)
        if self._backend == "pg":
            self._pg_upsert(entry)
        else:
            self._entries[entry.model_id] = entry
            self._save_json()

    def register_counted(
        self,
        entry: ModelEntry,
        *,
        lock_key: str,
        admit: Callable[[list[ModelEntry]], None],
    ) -> None:
        """Register a NEW ``entry`` only if ``admit`` accepts the registry as it stands.
        The read, the check and the write are ONE step against every other caller with
        the same ``lock_key``. INSERT-only: an existing row with ``entry``'s id is
        never updated, and the call raises ``ValueError`` instead.

        ``admit`` gets every row and raises to refuse, and then nothing is written. A
        budget ("at most N rows carry tag T") read and then written in two steps lets
        two writers both see room for one more (RSI PR-4 r1).

        PG: one transaction takes ``pg_advisory_xact_lock`` on the key, reads, calls
        ``admit`` and inserts with ``ON CONFLICT (model_id) DO NOTHING``. A second
        writer on the same key waits at the lock until the first commits, and then its
        read sees the first's row. The lock serialises only callers that take it: a
        row some other writer commits under the same id between the read and the
        insert makes the insert a no-op, which is refused, never an overwrite (RSI
        PR-4 r2).

        JSON: no lock. The guarantee is the DEPLOYMENT, not the backend: the file is
        written by one systemd weekly unit, which systemd never runs twice at once.
        The backend keeps every row in memory and rewrites the whole file on each
        write, so two processes sharing one file would lose each other's rows
        whatever this method does.
        """
        if entry.status not in VALID_STATUSES:
            msg = f"Invalid status '{entry.status}'. Valid: {VALID_STATUSES}"
            raise ValueError(msg)
        taken = f"registry row {entry.model_id!r} already exists; register_counted never updates"
        if self._backend != "pg":
            admit(self.list_all())
            if entry.model_id in self._entries:
                raise ValueError(taken)
            self.register(entry)
            return
        with self._get_db().transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_advisory_key(lock_key),))
            cur.execute("SELECT * FROM model_registry ORDER BY domain, version")
            cols = [d[0] for d in cur.description]
            admit([_row_to_entry(dict(zip(cols, row, strict=True))) for row in cur.fetchall()])
            cur.execute(self._INSERT_NEW_SQL, self._upsert_params(entry))
            if cur.rowcount != 1:
                raise ValueError(taken)

    def get(self, model_id: str) -> ModelEntry | None:
        """Get a model entry by ID."""
        if self._backend == "pg":
            return self._pg_get(model_id)
        return self._entries.get(model_id)

    def list_all(
        self,
        domain: str | None = None,
        status: str | None = None,
    ) -> list[ModelEntry]:
        """List models, optionally filtered by domain and/or status."""
        if self._backend == "pg":
            return self._pg_list(domain, status)
        entries = list(self._entries.values())
        if domain:
            entries = [e for e in entries if e.domain == domain]
        if status:
            entries = [e for e in entries if e.status == status]

        def _sort_key(e: ModelEntry) -> tuple[str, int]:
            return (e.domain, int(e.version) if str(e.version).isdigit() else 0)

        return sorted(entries, key=_sort_key)

    def promote(self, model_id: str, to_status: str = "production") -> None:
        """Promote a model. If promoting to production, demotes the current one."""
        if to_status not in VALID_STATUSES:
            msg = f"Invalid status '{to_status}'. Valid: {VALID_STATUSES}"
            raise ValueError(msg)

        if self._backend == "pg":
            self._pg_promote(model_id, to_status)
            return

        entry = self._entries.get(model_id)
        if entry is None:
            msg = f"Model '{model_id}' not found in registry"
            raise KeyError(msg)

        # Only one entry per (domain, status) is allowed for production,
        # shadow_production, and paper_active. When promoting into any of these,
        # demote the previous holder to deprecated. shadow_production never
        # demotes production — it runs alongside in paper mode; only the canary
        # flow (autopilot) promotes it onward after earning that spot.
        # paper_active is the paper-only tier BELOW production (WS1) and likewise
        # keeps at most one holder per domain.
        if to_status in ("production", "shadow_production", "paper_active"):
            for e in self._entries.values():
                if e.domain == entry.domain and e.status == to_status and e.model_id != model_id:
                    e.status = "deprecated"

        entry.status = to_status
        self._save_json()

    def transition(
        self,
        model_id: str,
        *,
        version: int,
        expected: str,
        to: str,
        require_tier_empty: bool = False,
        by: str,
        reason: str | None = None,
        then: Callable[[Any], None] | None = None,
        lock_keys: tuple[str, ...] = (),
    ) -> bool:
        """Move ``model_id`` from ``expected`` to ``to``, CONDITIONALLY, and record it.

        RSI S3 (design v3.2.1 §7, F7). Unlike :meth:`promote`, this never touches another
        row: it deprecates no holder. It writes only when, in ONE transaction:

        - the row is still ``expected`` AND still ``version``. ``register()``'s upsert can
          rewrite both, so the version from the caller's decision is bound;
        - with ``require_tier_empty``, no row of the domain holds ``to``.

        ``require_tier_empty`` on PG takes ``pg_advisory_xact_lock`` keyed on
        ``(domain, to)`` after the source row's ``FOR UPDATE`` and before the tier check.
        ``FOR UPDATE`` on an EMPTY tier locks nothing, so without the lock two writers could
        both read the tier empty and both write. The lock SERIALISES ``require_tier_empty``
        writers that go through ``transition()``, per (domain, tier), whatever the tier's
        index: the second one's check runs after the first commits and sees its holder.
        Writers that BYPASS ``transition()`` (``promote()``, a manual CLI promote, a raw
        UPDATE) do not take it and are NOT serialised by it. The two tiers 072 indexes
        (one ``paper_active`` per domain, one WEATHER ``shadow_production``) refuse a second
        holder regardless (a unique violation → False). Under READ COMMITTED (the server
        default; ``sibyl.db`` sets no other level), transitions take their locks in one
        order: the source row, then the tier lock, then the tier's rows. A STATUS CYCLE can
        still deadlock (T1 shadow→paper_active while T2 moves paper_active→shadow): one gets
        40P01, which RAISES (the weather flip reads it as REGISTRY_WRITE_FAILED,
        INSUFFICIENT). No production caller makes the reverse move. Production
        callers with ``require_tier_empty`` at RSI S3a-1:
        ``WeatherTournament._flip_to_shadow`` (weather ``shadow_production``); S3a-2 adds
        the canary's Edge A (``paper_active``).

        ``lock_keys`` (PG) are :meth:`register_counted` lock names. Each is taken with
        ``pg_advisory_xact_lock(_advisory_key(name))``, in sorted order, FIRST: before the
        source row's ``FOR UPDATE``. So the full order is the lock keys, the source row,
        the tier lock, the tier's rows. A weather θ's tier moves pass the family's
        registration lock (``weather_predictor.FAMILY_TAG``), the key the family's
        budgeted registration holds while it reads every row and inserts one: a move and
        a registration of the same family are serialised, in one order (RSI S3). The JSON
        backend has no lock to take and ignores them, under the same best-effort WARNING.

        The transition log row (``model_registry_transitions``) is written in the same
        transaction. It is the durable record of, e.g., when a θ entered paper_active.

        ``then(cur)`` (PG only) runs on the transition's own cursor after the log row, so
        its write commits with the transition or not at all (RSI S3a-1 (b): the weather
        flip and its pre-registration). If it raises, everything rolls back and
        :class:`TransitionSideEffectFailed` is raised. The JSON backend has no transaction
        to run it in and REFUSES it (``ValueError``): a caller cannot get a non-atomic
        write while believing it atomic.

        The JSON backend is BEST EFFORT, and every call says so (a WARNING naming the
        backend). Its conditions hold only against THIS process's in-memory snapshot of the
        registry, and its write is not atomic across processes: a concurrent writer's
        update can be lost (the last file write wins), and there is no advisory lock and no
        unique index. Production is the PG backend. If the registry file cannot be saved,
        the snapshot is restored and the error RAISES (nothing moved). If it is saved but
        the log line cannot be appended, the move PERSISTED: True, with a WARNING.

        Returns True when written, and False when a precondition does not hold (the
        source moved, the tier is occupied) or a partial unique index caught a
        concurrent claimant (a WARNING). Anything else, e.g. the database being down,
        RAISES: "not done" is an answer, an outage is not.
        """
        if to not in VALID_STATUSES:
            msg = f"Invalid status '{to}'. Valid: {VALID_STATUSES}"
            raise ValueError(msg)
        if then is not None and self._backend != "pg":
            msg = (
                f"transition(then=...) needs one transaction; the {self._backend} registry "
                "backend has none"
            )
            raise ValueError(msg)
        if self._backend == "pg":
            return self._pg_transition(
                model_id,
                version=int(version),
                expected=expected,
                to=to,
                require_tier_empty=require_tier_empty,
                by=by,
                reason=reason,
                then=then,
                lock_keys=lock_keys,
            )
        logger.warning(
            "registry transition %s v%s %s -> %s on the %s backend: BEST EFFORT (conditional "
            "only on this process's snapshot, not atomic across processes; a concurrent "
            "writer's update can be lost)",
            model_id,
            version,
            expected,
            to,
            self._backend,
        )
        entry = self._entries.get(model_id)
        if entry is None or entry.status != expected or int(entry.version) != int(version):
            return False
        if require_tier_empty and any(
            e.domain == entry.domain and e.status == to and e.model_id != model_id
            for e in self._entries.values()
        ):
            return False
        entry.status = to
        try:
            self._save_json()
        except Exception:
            entry.status = expected  # the file was not written: neither is the snapshot
            raise
        record = TransitionRecord(
            model_id=model_id,
            model_version=int(version),
            domain=entry.domain,
            from_status=expected,
            to_status=to,
            at=datetime.now(UTC).isoformat(),
            written_by=by,
            reason=reason,
        )
        try:
            with self._transitions_path().open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(record)) + "\n")
        except Exception:  # noqa: BLE001 — the move persisted; the log line is what is lost
            # The registry FILE is the truth on this backend and it is saved: the move
            # PERSISTED. Say so (True), and say loudly that its log line is missing.
            logger.warning(
                "registry transition %s v%s %s -> %s PERSISTED on the json backend, but its "
                "transition log line could not be appended to %s",
                model_id,
                version,
                expected,
                to,
                self._transitions_path(),
                exc_info=True,
            )
        return True

    def transitions(self, model_id: str, model_version: int) -> list[TransitionRecord]:
        """Every recorded transition of ``model_id`` at ``model_version``, oldest first."""
        if self._backend == "pg":
            rows = self._get_db().fetch_all_dicts(
                "SELECT model_id, model_version, domain, from_status, to_status, at, "
                "written_by, reason FROM model_registry_transitions "
                "WHERE model_id = %s AND model_version = %s ORDER BY at, transition_id",
                (model_id, int(model_version)),
            )
            return [
                TransitionRecord(
                    **{**r, "model_version": int(r["model_version"]), "at": str(r["at"])}
                )
                for r in rows or []
            ]
        path = self._transitions_path()
        if not path.exists():
            return []
        out = []
        for line in path.read_text().splitlines():
            if line.strip():
                rec = TransitionRecord(**json.loads(line))
                if rec.model_id == model_id and rec.model_version == int(model_version):
                    out.append(rec)
        return out

    def _transitions_path(self) -> Path:
        return self._path.with_name(self._path.stem + ".transitions.jsonl")

    def deprecate(self, model_id: str) -> None:
        """Mark a model as deprecated."""
        if self._backend == "pg":
            self._pg_set_status(model_id, "deprecated")
            return
        entry = self._entries.get(model_id)
        if entry is None:
            msg = f"Model '{model_id}' not found in registry"
            raise KeyError(msg)
        entry.status = "deprecated"
        self._save_json()

    def get_production(self, domain: str) -> ModelEntry | None:
        """Get the current production model for a domain.

        Only returns models with status == "production". shadow_production
        models are intentionally excluded so callers that route live orders
        through this helper never pick up a shadow candidate by accident.
        """
        if self._backend == "pg":
            return self._pg_get_production(domain)
        for e in self._entries.values():
            if e.domain == domain and e.status == "production":
                return e
        return None

    def get_shadow_production(self, domain: str) -> ModelEntry | None:
        """Get the current shadow_production model for a domain, if any.

        Used by the autopilot canary flow + tournament A/B runner to route
        a candidate in paper mode alongside the true production model.
        """
        if self._backend == "pg":
            db = self._get_db()
            row = db.fetch_one_dict(
                "SELECT * FROM model_registry WHERE domain = %s AND status = 'shadow_production'",
                (domain,),
            )
            return _row_to_entry(row) if row else None
        for e in self._entries.values():
            if e.domain == domain and e.status == "shadow_production":
                return e
        return None

    def get_paper_active(self, domain: str) -> ModelEntry | None:
        """Get the domain's ``paper_active`` model, or None.

        ``paper_active`` (WS1) is the PAPER-ONLY tier strictly BELOW
        ``production``: a ``shadow_production`` candidate that self-proved via the
        same-tick paired-comparison confirm is auto-advanced here so the PAPER
        active-trading surface can route it.

        A PURE reader — returns None when no paper_active candidate exists. The
        PAPER active-trading caller decides its own fallback explicitly (e.g.
        ``registry.get_paper_active(d) or registry.get_production(d)``), so this
        reader never silently hands back a different-tier model.

        SAFETY: this is a PAPER reader only. The LIVE path reads
        ``get_production`` / ``get_live_production``, which return exclusively
        ``production`` (+ the ``live_validated`` stamp) and can NEVER surface a
        ``paper_active`` entry — so nothing on the live-capital path is reachable
        through this accessor.
        """
        if self._backend == "pg":
            db = self._get_db()
            row = db.fetch_one_dict(
                "SELECT * FROM model_registry WHERE domain = %s AND status = 'paper_active'",
                (domain,),
            )
            return _row_to_entry(row) if row else None
        for e in self._entries.values():
            if e.domain == domain and e.status == "paper_active":
                return e
        return None

    def get_live_production(self, domain: str) -> ModelEntry | None:
        """Get the domain's production model ONLY if it is live-validated.

        ADR-021: the accessor any LIVE-routing consumer MUST use in place of
        ``get_production`` (which is the paper ``@production`` pointer, not a
        live-validation claim). Returns the production entry when its
        ``live_validated`` stamp is True, else None — so a production model that
        has not passed the two-stage gate can never be picked up for live capital.
        """
        prod = self.get_production(domain)
        if prod is not None and prod.live_validated:
            return prod
        return None

    def mark_live_validated(self, model_id: str, *, note: str) -> ModelEntry:
        """Stamp a model live-validated (ADR-021 two-stage gate verdict).

        The durable record that the gate (backtest entry + live-settled
        confirmation) judged this model worthy of live capital; ``note`` carries
        the evidence provenance. Intended caller: the promotion machinery /
        operator CLI. Refuses an empty note — no unexplained stamps.

        The note is an append-only ledger: first mark produces "validated <iso>: <note>",
        subsequent marks append additional "validated ..." lines. This mirrors the revoke
        behavior, which appends "revoked <iso>: <reason>" lines, preserving the full
        audit trail.
        """
        if not note or not note.strip():
            msg = "mark_live_validated requires a non-empty note (evidence provenance)"
            raise ValueError(msg)
        entry = self.get(model_id)
        if entry is None:
            msg = f"Model '{model_id}' not found in registry"
            raise KeyError(msg)

        # Persist-safe mutation — ordering contract:
        #   JSON backend: register() writes _entries[model_id] FIRST, then
        #   _save_json(). In-place mutation of the shared _entries ref before
        #   calling register() would leave _entries reflecting the new stamp
        #   even if _save_json() fails → split-brain (in-memory validated, disk
        #   not); a retry would then append a second "validated …" line onto the
        #   un-persisted note.
        #   PG backend: register() calls _pg_upsert() only and never touches
        #   _entries, so there is no _entries split-brain risk on that path.
        # Fix for both paths: build the updated entry via dataclasses.replace()
        # (no in-place mutation of the shared ref), snapshot the current _entries
        # slot, call register(), and restore _entries[model_id] on any exception
        # so in-memory and on-disk state stay in agreement. For the PG backend
        # _entries.get() returns None and the restore is a no-op — correct.
        iso_now = datetime.now(UTC).isoformat()
        validation_line = f"validated {iso_now}: {note.strip()}"
        prior = (entry.live_validation_note or "").strip()
        new_note = f"{prior}\n{validation_line}" if prior else validation_line
        updated = replace(
            entry,
            live_validated=True,
            live_validated_at=iso_now,
            live_validation_note=new_note,
        )
        _old = self._entries.get(model_id)
        try:
            self.register(updated)
        except Exception:
            # Restore: JSON register() swaps _entries[model_id] to `updated`
            # before _save_json() — put the original entry back so the
            # in-memory slot matches the un-modified on-disk state.
            if _old is not None:
                self._entries[model_id] = _old
            raise
        return updated

    def revoke_live_validation(self, model_id: str, *, reason: str) -> ModelEntry:
        """Safe-demote: clear the live-validation stamp, preserving the audit trail.

        The ADR-021 safe demote — sets ``live_validated`` False, clears
        ``live_validated_at``, and APPENDS "revoked <iso>: <reason>" to the note
        so the prior evidence and the reason for pulling it both survive. Refuses
        an empty reason.
        """
        if not reason or not reason.strip():
            msg = "revoke_live_validation requires a non-empty reason"
            raise ValueError(msg)
        entry = self.get(model_id)
        if entry is None:
            msg = f"Model '{model_id}' not found in registry"
            raise KeyError(msg)
        # Same persist-safe pattern as mark_live_validated — see comment there.
        revocation = f"revoked {datetime.now(UTC).isoformat()}: {reason.strip()}"
        prior = (entry.live_validation_note or "").strip()
        new_note = f"{prior}\n{revocation}" if prior else revocation
        updated = replace(
            entry,
            live_validated=False,
            live_validated_at=None,
            live_validation_note=new_note,
        )
        _old = self._entries.get(model_id)
        try:
            self.register(updated)
        except Exception:
            if _old is not None:
                self._entries[model_id] = _old
            raise
        return updated

    def compare(self, *model_ids: str) -> dict[str, dict[str, Any]]:
        """Compare metrics across models. Returns {model_id: {metric: value}}."""
        result: dict[str, dict[str, Any]] = {}
        for mid in model_ids:
            entry = self.get(mid)
            if entry is None:
                continue
            row: dict[str, Any] = {
                "domain": entry.domain,
                "version": entry.version,
                "status": entry.status,
                "n_features": entry.n_features,
            }
            row.update(entry.metrics)
            result[mid] = row
        return result

    # ── JSON backend ──────────────────────────────────────────────

    def _load_json(self) -> None:
        data = json.loads(self._path.read_text())
        for model_id, entry_data in data.items():
            entry_data["model_id"] = model_id
            self._entries[model_id] = _dict_to_entry(entry_data)

    def _save_json(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        for model_id, entry in sorted(self._entries.items()):
            d = asdict(entry)
            d.pop("model_id")
            data[model_id] = d
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
        tmp.rename(self._path)

    # ── PG backend ────────────────────────────────────────────────

    _UPSERT_SQL = """
        INSERT INTO model_registry (
            model_id, domain, version, path, status, trained_at, registered_at,
            n_features, features, n_features_original, assets, val_year,
            n_train, n_val, metrics, platt, feature_importance,
            hyperparams, model_size_bytes, description, parent_version, tags,
            live_validated, live_validated_at, live_validation_note
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s
        )
        ON CONFLICT (model_id) DO UPDATE SET
            domain = EXCLUDED.domain,
            version = EXCLUDED.version,
            path = EXCLUDED.path,
            status = EXCLUDED.status,
            trained_at = EXCLUDED.trained_at,
            n_features = EXCLUDED.n_features,
            features = EXCLUDED.features,
            n_features_original = EXCLUDED.n_features_original,
            assets = EXCLUDED.assets,
            val_year = EXCLUDED.val_year,
            n_train = EXCLUDED.n_train,
            n_val = EXCLUDED.n_val,
            metrics = EXCLUDED.metrics,
            platt = EXCLUDED.platt,
            feature_importance = EXCLUDED.feature_importance,
            hyperparams = EXCLUDED.hyperparams,
            model_size_bytes = EXCLUDED.model_size_bytes,
            description = EXCLUDED.description,
            parent_version = EXCLUDED.parent_version,
            tags = EXCLUDED.tags,
            -- Stamp columns: callers MUST carry these forward — see register() docstring.
            live_validated = EXCLUDED.live_validated,
            live_validated_at = EXCLUDED.live_validated_at,
            live_validation_note = EXCLUDED.live_validation_note
    """
    #: The same INSERT with no update half: a conflicting id inserts nothing, and
    #: ``rowcount`` 0 tells the caller (``register_counted``).
    _INSERT_NEW_SQL = (
        _UPSERT_SQL.split("ON CONFLICT (model_id) DO UPDATE SET")[0]
        + "ON CONFLICT (model_id) DO NOTHING"
    )

    def _pg_upsert(self, entry: ModelEntry) -> None:
        self._get_db().execute(self._UPSERT_SQL, self._upsert_params(entry))

    @staticmethod
    def _upsert_params(entry: ModelEntry) -> tuple[Any, ...]:
        return (
            entry.model_id,
            entry.domain,
            entry.version,
            entry.path,
            entry.status,
            entry.trained_at or None,
            entry.registered_at or None,
            entry.n_features,
            json.dumps(entry.features),
            entry.n_features_original,
            json.dumps(entry.assets),
            entry.val_year,
            entry.n_train,
            entry.n_val,
            json.dumps(entry.metrics),
            json.dumps(entry.platt) if entry.platt else None,
            json.dumps(entry.feature_importance) if entry.feature_importance else None,
            json.dumps(entry.hyperparams) if entry.hyperparams else None,
            entry.model_size_bytes,
            entry.description,
            entry.parent_version,
            json.dumps(entry.tags),
            entry.live_validated,
            entry.live_validated_at,
            entry.live_validation_note,
        )

    def _pg_get(self, model_id: str) -> ModelEntry | None:
        db = self._get_db()
        row = db.fetch_one_dict(
            "SELECT * FROM model_registry WHERE model_id = %s",
            (model_id,),
        )
        return _row_to_entry(row) if row else None

    def _pg_list(
        self,
        domain: str | None = None,
        status: str | None = None,
    ) -> list[ModelEntry]:
        db = self._get_db()
        clauses: list[str] = []
        params: list[Any] = []
        if domain:
            clauses.append("domain = %s")
            params.append(domain)
        if status:
            clauses.append("status = %s")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = db.fetch_all_dicts(
            f"SELECT * FROM model_registry{where} ORDER BY domain, version",
            tuple(params) or None,
        )
        return [_row_to_entry(r) for r in rows]

    def _pg_promote(self, model_id: str, to_status: str) -> None:
        db = self._get_db()
        with db.transaction() as conn:
            with conn.cursor() as cur:
                # Verify model exists
                cur.execute(
                    "SELECT domain FROM model_registry WHERE model_id = %s",
                    (model_id,),
                )
                row = cur.fetchone()
                if row is None:
                    msg = f"Model '{model_id}' not found in registry"
                    raise KeyError(msg)
                domain = row[0]

                if to_status in ("production", "shadow_production", "paper_active"):
                    # Only one entry per (domain, status) for these three.
                    cur.execute(
                        "UPDATE model_registry SET status = 'deprecated' "
                        "WHERE domain = %s AND status = %s AND model_id != %s",
                        (domain, to_status, model_id),
                    )

                cur.execute(
                    "UPDATE model_registry SET status = %s WHERE model_id = %s",
                    (to_status, model_id),
                )

    def _pg_transition(
        self,
        model_id: str,
        *,
        version: int,
        expected: str,
        to: str,
        require_tier_empty: bool,
        by: str,
        reason: str | None,
        then: Callable[[Any], None] | None = None,
        lock_keys: tuple[str, ...] = (),
    ) -> bool:
        db = self._get_db()
        try:
            with db.transaction() as conn:
                with conn.cursor() as cur:
                    # The caller's lock keys come FIRST, before any row lock, in one
                    # (sorted) order: register_counted takes the same key before it reads.
                    for key in sorted(set(lock_keys)):
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_advisory_key(key),))
                    cur.execute(
                        "SELECT domain FROM model_registry "
                        "WHERE model_id = %s AND status = %s AND version = %s FOR UPDATE",
                        (model_id, expected, version),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise _NotDone(f"{model_id} v{version} is not {expected}")
                    domain = row[0]
                    if require_tier_empty:
                        # FOR UPDATE locks nothing on an EMPTY tier, so every
                        # require_tier_empty transition into (domain, to) queues on this
                        # lock first; the check below then sees a committed winner. The
                        # partial unique indexes (072) back the two tiers they cover
                        # against writers that bypass transition().
                        cur.execute(
                            "SELECT pg_advisory_xact_lock(hashtext(%s))",
                            (f"{_TIER_LOCK_PREFIX}{domain}:{to}",),
                        )
                        cur.execute(
                            "SELECT model_id FROM model_registry "
                            "WHERE domain = %s AND status = %s AND model_id <> %s FOR UPDATE",
                            (domain, to, model_id),
                        )
                        holder = cur.fetchone()
                        if holder is not None:
                            raise _NotDone(f"{domain} {to} is held by {holder[0]}")
                    cur.execute(
                        "UPDATE model_registry SET status = %s "
                        "WHERE model_id = %s AND status = %s AND version = %s",
                        (to, model_id, expected, version),
                    )
                    if cur.rowcount != 1:
                        raise _NotDone(f"{model_id} v{version} moved during the transition")
                    cur.execute(
                        "INSERT INTO model_registry_transitions (model_id, model_version, "
                        "domain, from_status, to_status, written_by, reason) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        (model_id, version, domain, expected, to, by, reason),
                    )
                    if then is not None:
                        try:
                            then(cur)
                        except Exception as exc:
                            raise TransitionSideEffectFailed(
                                f"{model_id} v{version} {expected} -> {to}: its "
                                f"in-transaction write failed ({type(exc).__name__}: {exc})"
                            ) from exc
        except _NotDone as why:
            logger.info("registry transition %s -> %s not done: %s", expected, to, why)
            return False
        except Exception as exc:
            constraint = getattr(getattr(exc, "diag", None), "constraint_name", None)
            if getattr(exc, "pgcode", None) == _UNIQUE_VIOLATION and constraint in _TIER_INDEXES:
                logger.warning(
                    "registry transition %s v%s %s -> %s lost to a concurrent claimant "
                    "(unique index): %s",
                    model_id,
                    version,
                    expected,
                    to,
                    exc,
                )
                return False
            raise
        return True

    def _pg_set_status(self, model_id: str, status: str) -> None:
        db = self._get_db()
        row = db.fetch_one(
            "SELECT 1 FROM model_registry WHERE model_id = %s",
            (model_id,),
        )
        if row is None:
            msg = f"Model '{model_id}' not found in registry"
            raise KeyError(msg)
        db.execute(
            "UPDATE model_registry SET status = %s WHERE model_id = %s",
            (status, model_id),
        )

    def _pg_get_production(self, domain: str) -> ModelEntry | None:
        db = self._get_db()
        row = db.fetch_one_dict(
            "SELECT * FROM model_registry WHERE domain = %s AND status = 'production'",
            (domain,),
        )
        return _row_to_entry(row) if row else None

    # ── Scan (filesystem → register) ─────────────────────────────

    @classmethod
    def scan_models_dir(
        cls,
        models_dir: str | Path = "models",
        registry_path: str | Path | None = None,
    ) -> ModelRegistry:
        """Scan a models directory and build a registry from artifact files.

        Persists to whatever backend ``SIBYL_REGISTRY_BACKEND`` selects
        (ADR-011 Phase 1): under ``pg`` each scanned entry is upserted to
        PostgreSQL and ``registry.json`` is **not** written (the file is a
        gitignored PG-export); under ``json`` the file is written as before.
        An already-registered model's status/description/parent_version are
        preserved.
        """
        models_dir = Path(models_dir)
        if registry_path is None:
            registry_path = models_dir / "registry.json"

        registry = cls(path=registry_path)  # honors SIBYL_REGISTRY_BACKEND

        for subdir in sorted(models_dir.iterdir()):
            if not subdir.is_dir():
                continue
            entry = _scan_model_dir(subdir)
            if entry is not None:
                # get() is backend-aware and runs BEFORE this entry's upsert,
                # so it returns the prior state (preserve status), not the row
                # we are about to write.
                existing = registry.get(entry.model_id)
                if existing is not None:
                    entry.status = existing.status
                    entry.description = existing.description or entry.description
                    entry.parent_version = existing.parent_version or entry.parent_version
                    # Live-validation is operator/gate metadata, not derivable
                    # from artifacts — preserve it across a re-scan like status,
                    # else `sibyl model scan` would silently un-validate a model.
                    entry.live_validated = existing.live_validated
                    entry.live_validated_at = existing.live_validated_at
                    entry.live_validation_note = existing.live_validation_note
                registry._entries[entry.model_id] = entry
                if registry._backend == "pg":
                    registry._pg_upsert(entry)

        # JSON backend only: write the rebuilt file. Under pg the source of
        # truth is PostgreSQL and registry.json is regenerated by an export.
        if registry._backend != "pg":
            registry._save_json()
        return registry


#: The domains a model artifact can name, as a token of its model_id or a part of its path.
ARTIFACT_DOMAINS: tuple[str, ...] = (
    "crypto",
    "economics",
    "equities",
    "mlb",
    "nfl",
    "nhl",
    "weather",
)
_LEGACY_NFL_ID_PREFIX = "game_outcome"
_ID_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")


def infer_artifact_domain(model_id: str, path: str | Path | None = None) -> str | None:
    """The ONE domain a model_id names as a token (``sibyl_autopilot_mlb_1788063809`` ->
    ``mlb``), else the one a directory of ``path`` is named (``domains/nfl/models/...``),
    else ``None``. Two domains named at the same level is ambiguous: ``None``.

    Tokens, not a prefix: the autopilot's ``sibyl_autopilot_<domain>_<ts>`` ids START with
    no domain, so the scanner's old ``startswith`` match missed every one of them and its
    "nfl" default filed 27 of the 50 such rows under nfl on gmk (9 mlb, 18 nhl, registry
    read 2026-11-28).
    """
    named = {t for t in _ID_TOKEN_SPLIT.split(model_id.lower()) if t in ARTIFACT_DOMAINS}
    if len(named) == 1:
        return named.pop()
    if named or path is None:
        return None
    parts = {part.lower() for part in Path(path).parts if part.lower() in ARTIFACT_DOMAINS}
    return parts.pop() if len(parts) == 1 else None


def _scan_model_dir(path: Path) -> ModelEntry | None:
    """Scan a single model directory and build a ModelEntry."""
    model_id = path.name

    # Detect domain from artifacts
    metrics_file = path / "metrics.json"
    metadata_file = path / "metadata.json"

    bayesian_posterior = path / "bayesian" / "posterior.json"

    if metrics_file.exists():
        return _scan_crypto_model(path, model_id)
    elif metadata_file.exists():
        return _scan_nfl_model(path, model_id)
    elif bayesian_posterior.exists():
        return _scan_bayesian_model(path, model_id)
    return None


def _scan_crypto_model(path: Path, model_id: str) -> ModelEntry:
    """Build entry from crypto model artifacts."""
    metrics_raw = json.loads((path / "metrics.json").read_text())

    # Parse version from model_id (crypto_v5 -> 5)
    version = _parse_version(model_id)

    # Features
    features: list[str] = []
    features_file = path / "features.json"
    if features_file.exists():
        features = json.loads(features_file.read_text())

    # Platt calibration
    platt = None
    platt_file = path / "platt.json"
    if platt_file.exists():
        platt = json.loads(platt_file.read_text())

    # Feature importance
    importance = None
    imp_file = path / "feature_importance.json"
    if imp_file.exists():
        importance = json.loads(imp_file.read_text())

    # Model size
    model_file = path / "model.json"
    model_size = model_file.stat().st_size if model_file.exists() else 0

    # Trained timestamp from model file mtime
    trained_at = _get_mtime_iso(model_file if model_file.exists() else path)

    # Extract clean metrics (without training config fields)
    training_keys = {
        "n_train",
        "n_val",
        "n_features",
        "n_features_original",
        "n_pruned",
        "best_iteration",
        "val_year",
        "assets",
        "tuned_params",
    }
    clean_metrics = {k: v for k, v in metrics_raw.items() if k not in training_keys}

    # Hyperparams from tuned_params
    hyperparams = metrics_raw.get("tuned_params")

    return ModelEntry(
        model_id=model_id,
        domain="crypto",
        version=version,
        path=str(path),
        status="deprecated",  # Default; caller sets production
        trained_at=trained_at,
        registered_at=datetime.now(UTC).isoformat(),
        n_features=metrics_raw.get("n_features", len(features)),
        features=features,
        n_features_original=metrics_raw.get("n_features_original"),
        assets=metrics_raw.get("assets", []),
        val_year=metrics_raw.get("val_year"),
        n_train=metrics_raw.get("n_train"),
        n_val=metrics_raw.get("n_val"),
        metrics=clean_metrics,
        platt=platt,
        feature_importance=importance,
        hyperparams=hyperparams,
        model_size_bytes=model_size,
    )


def _scan_nfl_model(path: Path, model_id: str) -> ModelEntry:
    """Build entry from NFL model artifacts."""
    metadata = json.loads((path / "metadata.json").read_text())
    version = _parse_version(model_id)

    # Features
    features: list[str] = []
    for fname in ("feature_names.json", "features.json"):
        fpath = path / fname
        if fpath.exists():
            features = json.loads(fpath.read_text())
            break

    # Feature importance
    importance = None
    imp_file = path / "feature_importance.json"
    if imp_file.exists():
        importance = json.loads(imp_file.read_text())

    # Model size: sum of *_model.json (NFL/MLB/NHL plural artifacts) plus a
    # bare model.json (equities LightGBM single-file artifact). Without the
    # singular fallback equities models reported size=0.
    model_size = sum(f.stat().st_size for f in path.glob("*_model.json"))
    bare_model = path / "model.json"
    if bare_model.exists() and not (path / "spread_model.json").exists():
        model_size += bare_model.stat().st_size

    # Trained timestamp — prefer metadata's recorded `trained_at` so the
    # registry reflects the model's training time, not whenever the dir was
    # last touched. Fall back to the first artifact's mtime, then to dir
    # mtime. Mirrors the pattern at _scan_bayesian_model:612.
    #
    # Equities models ship a single `model.json` (LightGBM Booster), not the
    # NFL-style `*_model.json` triple. Without the fallback below the glob
    # missed the artifact and `_get_mtime_iso(path)` returned the dir mtime
    # instead — registry showed 2026-03-22 for equities_v7 while metadata
    # said 2026-04-12. Stream 7a fix: read metadata.trained_at first.
    model_files = list(path.glob("*_model.json"))
    if not model_files and bare_model.exists():
        model_files = [bare_model]
    ref_file = model_files[0] if model_files else path
    trained_at = metadata.get("trained_at") or _get_mtime_iso(ref_file)

    # Metrics are nested under "metrics" key
    raw_metrics = metadata.get("metrics", {})
    # Also include training_time if present
    if "training_time_seconds" in metadata:
        raw_metrics["training_time_seconds"] = metadata["training_time_seconds"]

    # The trainer's own record first, then the one domain the model_id or path names.
    domain = metadata.get("domain") or infer_artifact_domain(model_id, path)
    if not domain:
        # NFL's own artifact family (the trainer's default dir is game_outcome_v2) is the
        # only id that names no domain and is still filed as nfl. Anything else is
        # "unknown", as _scan_bayesian_model files it: a guessed domain is how 27 of 50
        # sibyl_autopilot_* rows landed under nfl (fix 2026-11-28).
        domain = "nfl" if model_id.startswith(_LEGACY_NFL_ID_PREFIX) else "unknown"

    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=version,
        path=str(path),
        status="deprecated",
        trained_at=trained_at,
        registered_at=datetime.now(UTC).isoformat(),
        n_features=metadata.get("n_features", len(features)),
        features=features,
        assets=[],
        val_year=metadata.get("val_season"),
        n_train=metadata.get("n_train"),
        n_val=metadata.get("n_val"),
        metrics=raw_metrics,
        feature_importance=importance,
        hyperparams=metadata.get("hyperparams"),
        model_size_bytes=model_size,
    )


def _scan_bayesian_model(path: Path, model_id: str) -> ModelEntry:
    """Build entry from Bayesian (Stan/R) model artifacts."""
    posterior_file = path / "bayesian" / "posterior.json"
    posterior = json.loads(posterior_file.read_text())
    version = _parse_version(model_id)

    # Infer domain from model_id prefix
    domain = model_id.rsplit("_bayesian", 1)[0] if "_bayesian" in model_id else "unknown"

    features = posterior.get("feature_names", [])
    diag = posterior.get("diagnostics", {})

    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=version,
        path=str(path),
        status="experimental",
        trained_at=_get_mtime_iso(posterior_file),
        registered_at=datetime.now(UTC).isoformat(),
        n_features=len(features),
        features=features,
        assets=[],
        metrics={
            "n_draws": posterior.get("n_draws"),
            "n_regimes": posterior.get("n_regimes"),
            "rhat_max": diag.get("rhat_max"),
            "ess_bulk_min": diag.get("ess_bulk_min"),
            "n_divergent": diag.get("n_divergent"),
        },
        hyperparams={
            "model_type": posterior.get("model_type"),
            "n_regimes": posterior.get("n_regimes"),
        },
        model_size_bytes=posterior_file.stat().st_size,
    )


def _parse_version(model_id: str) -> int:
    """Extract version number from model ID like 'crypto_v5' -> 5."""
    parts = model_id.rsplit("_v", 1)
    if len(parts) == 2:
        try:
            return int(parts[1])
        except ValueError:
            pass
    return 0


def _get_mtime_iso(path: Path) -> str:
    """Get file modification time as ISO 8601 string."""
    ts = os.path.getmtime(path)
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def _dict_to_entry(d: dict[str, Any]) -> ModelEntry:
    """Convert a dict to a ModelEntry, handling missing fields gracefully."""
    return ModelEntry(
        model_id=d["model_id"],
        domain=d.get("domain", ""),
        version=d.get("version", 0),
        path=d.get("path", ""),
        status=d.get("status", "experimental"),
        trained_at=d.get("trained_at", ""),
        registered_at=d.get("registered_at", ""),
        n_features=d.get("n_features", 0),
        features=d.get("features", []),
        n_features_original=d.get("n_features_original"),
        assets=d.get("assets", []),
        val_year=d.get("val_year"),
        n_train=d.get("n_train"),
        n_val=d.get("n_val"),
        metrics=d.get("metrics", {}),
        platt=d.get("platt"),
        feature_importance=d.get("feature_importance"),
        hyperparams=d.get("hyperparams"),
        model_size_bytes=d.get("model_size_bytes", 0),
        description=d.get("description", ""),
        parent_version=d.get("parent_version"),
        tags=d.get("tags", []),
        # Live-validation stamp — absent in pre-050 JSON → un-validated.
        # bool() normalises JSON null (Python None) to False, matching
        # _row_to_entry which already uses bool(row.get("live_validated", False)).
        live_validated=bool(d.get("live_validated", False)),
        live_validated_at=d.get("live_validated_at"),
        live_validation_note=d.get("live_validation_note"),
    )


def _row_to_entry(row: dict[str, Any]) -> ModelEntry:
    """Convert a PG row dict to a ModelEntry."""

    def _json_or(val: Any, default: Any) -> Any:
        if val is None:
            return default
        if isinstance(val, str):
            return json.loads(val)
        return val  # already parsed by psycopg2

    return ModelEntry(
        model_id=row["model_id"],
        domain=row.get("domain", ""),
        version=row.get("version", 0),
        path=row.get("path", ""),
        status=row.get("status", "experimental"),
        trained_at=str(row["trained_at"]) if row.get("trained_at") else "",
        registered_at=str(row["registered_at"]) if row.get("registered_at") else "",
        n_features=row.get("n_features", 0),
        features=_json_or(row.get("features"), []),
        n_features_original=row.get("n_features_original"),
        assets=_json_or(row.get("assets"), []),
        val_year=row.get("val_year"),
        n_train=row.get("n_train"),
        n_val=row.get("n_val"),
        metrics=_json_or(row.get("metrics"), {}),
        platt=_json_or(row.get("platt"), None),
        feature_importance=_json_or(row.get("feature_importance"), None),
        hyperparams=_json_or(row.get("hyperparams"), None),
        model_size_bytes=row.get("model_size_bytes", 0),
        description=row.get("description", ""),
        parent_version=row.get("parent_version"),
        # tags column may not exist in older PG schemas — _json_or → [] when absent.
        tags=_json_or(row.get("tags"), []),
        # Live-validation stamp — absent in pre-050 rows → un-validated.
        live_validated=bool(row.get("live_validated", False)),
        live_validated_at=(str(row["live_validated_at"]) if row.get("live_validated_at") else None),
        live_validation_note=row.get("live_validation_note"),
    )
