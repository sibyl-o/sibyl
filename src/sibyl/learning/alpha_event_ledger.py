"""Alpha event ledger — the ADR-021 Phase-1 provenance + measurement keystone.

Two-phase, PG-backed write that finally ties a *settlement* back to the
(``model_id``, ``model_version``) that produced the *prediction* — the root
gap ADR-021 fixes (``SettlementEvent`` carries no model identity, and
``PerModelTracker`` buckets by domain not model, so per-(model, version)
rolling IC is structurally impossible today).

Phase 1 (``record_prediction``)
    One immutable row per prediction, minted at decision time — *including*
    gate-rejected / unfilled WATCH/HOLD names, because we measure the **model**
    not the executor and 99% of scored names never fill. Provenance
    (``prediction_id``, ``feature_set_id``, ``model_id`` / ``model_version`` /
    ``model_dir`` / ``regime_id`` / ``challenger_name``) is minted/stamped onto
    ``Signal.metadata`` by the caller (see ``mint_signal_provenance``) and read
    back off the signal here.

Phase 2 (``mark_settled``)
    Back-fill the open row on resolve, matched by ``prediction_id`` (preferred)
    or the natural key. Computes ``realized_pnl_cents = gross - cost`` and
    ``time_to_resolution_hours``.

Correctness invariants (ADR-021 §5)
-----------------------------------
* **Replay double-count.** PgEventBus replays the last 24h on every restart +
  NOTIFY-fans cross-process, so ``mark_settled`` dedups on
  ``(contract_id, settled_at)`` via :meth:`_settlement_key` (copied verbatim
  from ``PerModelTracker._settlement_key``). The ``UNIQUE`` natural key on the
  table is the DB-level backstop. This is the exact mechanism behind the prior
  11x economics double-count.
* **Backtest pollution.** ``walk_forward_live`` publishes through the same bus;
  ``mark_settled`` drops events flagged ``is_backtest`` so synthetic
  settlements never enter the production scoreboard. ``record_prediction``
  *tags* (does not drop) ``is_backtest`` so paper/backtest cohorts can be
  partitioned later without rebuilding (ADR-021 §5).
* **Gross vs net.** ``realized_pnl_cents`` on a ``SettlementEvent`` is GROSS
  (the crypto +78% incident was zero-fee accounting). ``cost_cents`` must come
  from the venue CostModel/TCA at join time; when unknown it is left NULL — a
  NULL is the explicit "un-costed / gross" flag, never trust gross as net.
* **Fail-soft.** Every DB op is best-effort and logged; a ledger write failure
  must never break the trade / settle path.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sibyl.learning.settlement_bus import SettlementEvent
    from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


class _DbLike(Protocol):
    """The slice of ``SibylDatabase`` the ledger needs (lets tests inject a fake)."""

    def execute(self, query: str, params: tuple[Any, ...] | None = ...) -> None: ...

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> tuple[Any, ...] | None: ...


# ── Provenance mint ────────────────────────────────────────────────────────


def feature_set_id(model_dir: Path | str | None) -> str | None:
    """Deterministic sha256 over the ordered ``feature_schema.json`` feature names.

    Stable per ``model_dir`` (the schema is frozen alongside the trained model),
    so the same model always mints the same id and a feature-set change is a new
    id. Returns ``None`` when no schema is on disk (model trained before the
    schema artifact, or ``model_dir`` unknown) — callers carry NULL.
    """
    if model_dir is None:
        return None
    try:
        from sibyl.models.feature_schema import read_feature_schema

        schema = read_feature_schema(model_dir)
        if schema is None:
            return None
        names = schema.feature_names()
    except Exception:
        logger.debug("feature_set_id mint failed for %s", model_dir, exc_info=True)
        return None
    if not names:
        return None
    # Ordered names, NUL-joined so reordering / name collisions can't alias.
    digest = hashlib.sha256("\x00".join(names).encode("utf-8")).hexdigest()
    return digest


def mint_signal_provenance(
    signal: Signal,
    *,
    model_id: str,
    model_version: int | None,
    model_dir: Path | str | None = None,
    regime_id: str | None = None,
    challenger_name: str | None = None,
) -> str:
    """Mint + stamp the provenance spine onto ``Signal.metadata`` (ADR-021 §1b).

    Mints ``prediction_id`` (uuid4 — durable PK; ``trace_id`` is ephemeral and
    48-bit) and ``feature_set_id`` (sha256 of the model's feature schema), then
    stamps ``model_id`` / ``model_version`` / ``model_dir`` / ``feature_set_id``
    / ``regime_id`` / ``challenger_name`` into ``signal.metadata`` so they ride
    the existing JSONL-context dict to settlement. Returns the ``prediction_id``.

    Idempotent on re-stamp: a signal that already carries a ``prediction_id``
    keeps it (so a re-scored-then-recorded name is one prediction, not two).
    """
    meta = signal.metadata if signal.metadata else {}
    prediction_id = meta.get("prediction_id") or uuid.uuid4().hex
    meta["prediction_id"] = prediction_id
    meta["model_id"] = model_id
    meta["model_version"] = model_version
    if model_dir is not None:
        meta["model_dir"] = str(model_dir)
    fsid = meta.get("feature_set_id") or feature_set_id(model_dir)
    if fsid is not None:
        meta["feature_set_id"] = fsid
    if regime_id is not None:
        meta["regime_id"] = regime_id
    if challenger_name is not None:
        meta["challenger_name"] = challenger_name
    signal.metadata = meta
    return prediction_id


# ── Ledger ─────────────────────────────────────────────────────────────────


class AlphaEventLedger:
    """Two-phase, PG-backed alpha event ledger (ADR-021 P1-1).

    Best-effort by construction: a ``None`` / unavailable DB or any write
    failure degrades to a logged no-op so the trade and settle paths are never
    blocked. ``db`` defaults to the shared ``SibylDatabase`` pool; tests inject
    a fake implementing :class:`_DbLike`.
    """

    _INSERT_COLUMNS = (
        "prediction_id",
        "trace_id",
        "model_id",
        "model_version",
        "model_dir",
        "challenger_name",
        "feature_set_id",
        "domain",
        "strategy",
        "regime_id",
        "contract_id",
        "event_ticker",
        "predicted_prob",
        "predicted_rank",
        "market_price_cents",
        "edge_cents",
        "side",
        "side_known",
        "predicted_at",
        "horizon_bucket",
        "strike_type",
        "floor_strike",
        "cap_strike",
        "is_backtest",
    )

    def __init__(self, db: _DbLike | None = None) -> None:
        self._db_explicit = db
        # Seen-set of settlement identities already folded in this process —
        # fast-path guard mirroring PerModelTracker. The DB UNIQUE + the
        # open-row-UPDATE idempotency are the durable cross-restart backstop.
        self._seen: set[str] = set()

    @property
    def _db(self) -> _DbLike | None:
        if self._db_explicit is not None:
            return self._db_explicit
        try:
            from sibyl.db import get_db

            return get_db()
        except Exception:
            logger.debug("AlphaEventLedger: no DB available", exc_info=True)
            return None

    @staticmethod
    def _settlement_key(event: SettlementEvent) -> str:
        """Stable identity for a settlement: contract + settle time.

        Copied verbatim from ``PerModelTracker._settlement_key`` (model_tracker.py)
        — the dedup key PgEventBus's docstring tells counting subscribers to use.
        ``settled_at`` is rendered via isoformat so the key round-trips through
        JSON persistence unchanged.
        """
        settled = getattr(event, "settled_at", None)
        settled_s = settled.isoformat() if settled is not None else ""
        return f"{event.contract_id}|{settled_s}"

    # -- Phase 1: prediction --------------------------------------------------

    def record_prediction(
        self,
        signal: Signal,
        *,
        market_price_cents: int | None = None,
        predicted_rank: int | None = None,
        event_ticker: str | None = None,
        horizon_bucket: str | None = None,
        strike_type: str | None = None,
        floor_strike: float | None = None,
        cap_strike: float | None = None,
        is_backtest: bool = False,
    ) -> str | None:
        """Insert the open (unsettled) ledger row for one prediction.

        Reads the provenance spine off ``signal.metadata`` (stamped by
        :func:`mint_signal_provenance`). Returns the ``prediction_id`` on a
        successful insert, else ``None`` (missing provenance, no DB, or a write
        error — all logged, never raised). Idempotent via the table's natural
        key (``ON CONFLICT DO NOTHING``).
        """
        try:
            return self._record_prediction(
                signal,
                market_price_cents=market_price_cents,
                predicted_rank=predicted_rank,
                event_ticker=event_ticker,
                horizon_bucket=horizon_bucket,
                strike_type=strike_type,
                floor_strike=floor_strike,
                cap_strike=cap_strike,
                is_backtest=is_backtest,
            )
        except Exception:
            logger.warning(
                "AlphaEventLedger.record_prediction failed for %s",
                getattr(signal, "contract_id", "?"),
                exc_info=True,
            )
            return None

    def _record_prediction(
        self,
        signal: Signal,
        *,
        market_price_cents: int | None,
        predicted_rank: int | None,
        event_ticker: str | None,
        horizon_bucket: str | None,
        strike_type: str | None,
        floor_strike: float | None,
        cap_strike: float | None,
        is_backtest: bool,
    ) -> str | None:
        meta: dict[str, Any] = dict(signal.metadata or {})
        model_id = meta.get("model_id")
        model_version = meta.get("model_version")
        # model_id is NOT NULL + FK; model_version is NOT NULL. Without both we
        # cannot honestly attribute the prediction — skip rather than fabricate.
        if not model_id or model_version is None:
            logger.debug(
                "AlphaEventLedger: skipping %s — unresolved model identity "
                "(model_id=%r model_version=%r)",
                getattr(signal, "contract_id", "?"),
                model_id,
                model_version,
            )
            return None

        prediction_id = meta.get("prediction_id") or uuid.uuid4().hex
        if market_price_cents is None:
            market_price_cents = getattr(signal, "price_cents", None)
        side = getattr(getattr(signal, "side", None), "value", None)
        contract_id = signal.contract_id
        if event_ticker is None:
            event_ticker = _default_event_ticker(contract_id)
        predicted_at = getattr(signal, "created_at", None) or datetime.now(UTC)

        values = (
            prediction_id,
            meta.get("trace_id"),
            str(model_id),
            int(model_version),
            meta.get("model_dir"),
            meta.get("challenger_name"),
            meta.get("feature_set_id"),
            getattr(signal, "domain", "") or "",
            getattr(signal, "strategy", None),
            meta.get("regime_id"),
            contract_id,
            event_ticker,
            float(signal.model_prob),
            predicted_rank,
            int(market_price_cents) if market_price_cents is not None else None,
            int(signal.edge_cents) if getattr(signal, "edge_cents", None) is not None else None,
            side,
            bool(side),
            predicted_at,
            horizon_bucket,
            strike_type,
            floor_strike,
            cap_strike,
            bool(is_backtest),
        )

        db = self._db
        if db is None:
            return None

        placeholders = ", ".join(["%s"] * len(self._INSERT_COLUMNS))
        cols = ", ".join(self._INSERT_COLUMNS)
        db.execute(
            f"INSERT INTO alpha_event_ledger ({cols}) VALUES ({placeholders}) "
            "ON CONFLICT ON CONSTRAINT alpha_event_ledger_natural_key DO NOTHING",
            values,
        )
        logger.debug(
            "AlphaEventLedger: recorded prediction %s (%s / %s v%s)",
            prediction_id,
            contract_id,
            model_id,
            model_version,
        )
        return prediction_id

    # -- Phase 2: settlement --------------------------------------------------

    def mark_settled(
        self,
        event: SettlementEvent,
        *,
        is_backtest: bool = False,
        cost_cents: int | None = None,
        settle_reason: str | None = None,
    ) -> bool:
        """Back-fill the settlement onto the open row (ADR-021 §1c).

        Matched by ``prediction_id`` (preferred) else the natural key. Returns
        ``True`` iff a row was written. Dedups on ``(contract_id, settled_at)``
        and drops ``is_backtest`` events (backtest pollution gate). Fail-soft.
        """
        try:
            return self._mark_settled(
                event,
                is_backtest=is_backtest,
                cost_cents=cost_cents,
                settle_reason=settle_reason,
            )
        except Exception:
            logger.warning(
                "AlphaEventLedger.mark_settled failed for %s",
                getattr(event, "contract_id", "?"),
                exc_info=True,
            )
            return False

    def _mark_settled(
        self,
        event: SettlementEvent,
        *,
        is_backtest: bool,
        cost_cents: int | None,
        settle_reason: str | None,
    ) -> bool:
        # Backtest pollution gate: synthetic settlements never enter the ledger.
        if is_backtest:
            return False

        # Replay dedup (highest-severity gotcha): PgEventBus replays 24h on
        # restart + NOTIFY-fans cross-process.
        key = self._settlement_key(event)
        if key in self._seen:
            logger.debug("AlphaEventLedger: duplicate settlement %s ignored", key)
            return False
        self._seen.add(key)

        db = self._db
        if db is None:
            return False

        gross = int(getattr(event, "realized_pnl_cents", 0) or 0)
        cost = cost_cents if cost_cents is not None else getattr(event, "cost_cents", None)
        # Gross vs net: subtract cost only when known; a NULL cost is the
        # explicit "un-costed / gross" flag (never trust gross as net).
        realized = gross - int(cost) if cost is not None else gross
        outcome = bool(event.outcome)
        settled_price = 100 if outcome else 0
        settled_at = event.settled_at
        opened_at = getattr(event, "opened_at", None)
        ttr_hours: float | None = None
        if opened_at is not None and isinstance(settled_at, datetime):
            try:
                ttr_hours = (settled_at - opened_at).total_seconds() / 3600.0
            except Exception:
                ttr_hours = None

        cost_val = int(cost) if cost is not None else None
        settle_fields = (
            outcome,
            settled_price,
            gross,
            cost_val,
            realized,
            settled_at,
            settle_reason or getattr(event, "settle_reason", None),
            ttr_hours,
        )

        prediction_id = getattr(event, "prediction_id", None)

        # 1) Update the open row by prediction_id (preferred).
        if prediction_id:
            row = db.execute_returning(
                "UPDATE alpha_event_ledger SET "
                "outcome=%s, settled_price_cents=%s, gross_pnl_cents=%s, "
                "cost_cents=%s, realized_pnl_cents=%s, settled_at=%s, "
                "settle_reason=%s, time_to_resolution_hours=%s "
                "WHERE prediction_id=%s AND settled_at IS NULL "
                "RETURNING prediction_id",
                (*settle_fields, prediction_id),
            )
            if row is not None:
                return True

        # 2) Fall back to the natural key when the event carries model identity.
        model_id = getattr(event, "model_id", None)
        model_version = getattr(event, "model_version", None)
        if model_id and model_version is not None and opened_at is not None:
            row = db.execute_returning(
                "UPDATE alpha_event_ledger SET "
                "outcome=%s, settled_price_cents=%s, gross_pnl_cents=%s, "
                "cost_cents=%s, realized_pnl_cents=%s, settled_at=%s, "
                "settle_reason=%s, time_to_resolution_hours=%s "
                "WHERE model_id=%s AND model_version=%s AND contract_id=%s "
                "AND predicted_at=%s AND settled_at IS NULL "
                "RETURNING prediction_id",
                (
                    *settle_fields,
                    str(model_id),
                    int(model_version),
                    event.contract_id,
                    opened_at,
                ),
            )
            if row is not None:
                return True

        # 3) No open row (legacy / missing provenance) → settlement-only insert,
        #    but only when we have a registry-valid model_id (FK) + version, and
        #    not already present (cross-restart replay guard).
        if not model_id or model_version is None:
            logger.debug(
                "AlphaEventLedger: settlement %s has no open row and no model "
                "identity — skipping settlement-only insert",
                key,
            )
            return False

        existing = db.execute_returning(
            "SELECT 1 FROM alpha_event_ledger WHERE contract_id=%s AND settled_at=%s LIMIT 1",
            (event.contract_id, settled_at),
        )
        if existing is not None:
            return False

        new_pred_id = uuid.uuid4().hex
        predicted_at = opened_at or settled_at
        db.execute(
            "INSERT INTO alpha_event_ledger ("
            "prediction_id, trace_id, model_id, model_version, regime_id, "
            "domain, contract_id, event_ticker, predicted_prob, "
            "market_price_cents, edge_cents, side, side_known, predicted_at, "
            "outcome, settled_price_cents, gross_pnl_cents, cost_cents, "
            "realized_pnl_cents, settled_at, settle_reason, "
            "time_to_resolution_hours, is_backtest"
            ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT ON CONSTRAINT alpha_event_ledger_natural_key DO NOTHING",
            (
                new_pred_id,
                getattr(event, "trace_id", None),
                str(model_id),
                int(model_version),
                getattr(event, "regime_id", None),
                getattr(event, "domain", "") or "",
                event.contract_id,
                _default_event_ticker(event.contract_id),
                float(getattr(event, "predicted_prob", 0.0) or 0.0),
                getattr(event, "entry_price_cents", None),
                getattr(event, "edge_cents", None),
                getattr(event, "side", None),
                bool(getattr(event, "side_known", True)),
                predicted_at,
                outcome,
                settled_price,
                gross,
                cost_val,
                realized,
                settled_at,
                settle_reason or getattr(event, "settle_reason", None),
                ttr_hours,
                False,
            ),
        )
        return True


def _default_event_ticker(contract_id: str) -> str:
    """Best-effort dedup spine: strip a trailing ``-TEAM`` suffix.

    Binary games list two contracts per event (correlated-bet trap); the
    event_ticker is the shared key. Multi-outcome / scalar-bracket families get
    a more precise key from their parser at the per-domain wiring (PR-3); this
    is the conservative default.
    """
    if "-" in contract_id:
        return contract_id.rsplit("-", 1)[0]
    return contract_id
