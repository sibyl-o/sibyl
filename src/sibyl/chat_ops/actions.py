"""ChatActions — PG-backed action queue for Telegram-mediated approvals.

Producer (LiveTrader / KillSwitch wrapper / festina-gate-chat / etc.):
    >>> action_id = ChatActions().request(
    ...     kind="HALT", payload={"reason": "stop loss"}, expires_in_seconds=60
    ... )

Poller (chat_ops/telegram_poller.py, run as a long-lived daemon —
NOT through OpenClaw; see chat_ops/__init__.py for the entrypoint):
    >>> for a in ChatActions().pending(kinds=["HALT", "TRADE", "GATE"]):
    ...     send_telegram_with_inline_kb(a)

User taps button → poller's getUpdates long-poll picks up the
callback_query → parses "<action_id>:<verb>" → calls
ChatActions().confirm() / .deny() directly. No CLI shellout.

Producer (polls again, sees confirmed):
    >>> for a in ChatActions().consumable(kinds=["HALT"]):
    ...     do_thing(a.payload); ChatActions().mark_consumed(a.action_id, outcome={...})
"""

from __future__ import annotations

import json
import logging
import os
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.db import get_db

# Loose typing on the event hook so this module never depends on the
# optional ``dashboard`` extra (FastAPI / Starlette). The portal wires a
# ``lambda evt: bus.publish_sync(evt)`` here at request time.
EventHook = Callable[[dict[str, Any]], None]

logger = logging.getLogger(__name__)

# Producers + consumers for each kind (audit-doc closure for OC1 / Phase B #19;
# the 2026-05-15 pipeline audit incorrectly flagged TRADE as having "no obvious
# production caller" — see PR-D1 for verification). When adding a new kind,
# extend this comment so the next audit doesn't repeat the mistake:
#
#   HALT      producer: cli/kill_switch_cli.py + risk/halt_consumer.py
#             consumer: risk/halt_consumer.py + monitoring/strategy_kill_switch.py
#   GATE      producer: trading/festina/gate_chat.py:request_gate_actions
#             consumer: Festina gate before order placement
#   TRADE     producer: execution/trade_approval.py:TradeApprovalGate.check (lines 74-125)
#             consumer: cli/chatops_cli.py resolve + execution/trade_approval gate
#             tests:    tests/unit/execution/test_trade_approval.py
#                       tests/unit/chat_ops/test_actions.py (session_cumulative_notional)
#                       tests/unit/chat_ops/test_trade_kind_active.py (PR-D1 regression)
#   PROMOTE   producer: research/tournament.py:auto_promote_eligible
#             consumer: cli/lessons_cli.py emit + model registry mutate
#   DEPRECATE producer: research/tournament.py:auto_promote_eligible (24h rollback)
#             consumer: model registry mutate
#   PROMOTION_APPROVAL
#             producer: cli/models_cli.py:model_promote_from_shadow_impl
#                       (the operator's ADR-004 §7 / ADR-005 shadow→live sign-off)
#             consumer: monitoring/paper_soak.py:_approval_status (the four-gate
#                       promotion board reads the latest resolved row per domain)
#             Recorded already-confirmed (status='confirmed') via
#             record_promotion_approval — it IS the approval, not a request
#             waiting on Telegram. Added 2026-06-10 via migration 037; before
#             that the consumer existed but no producer or schema did, so the
#             operator gate was a dead end.
# `ALERT` (added 2026-05-21 via migration 021, γ-2 from IR audit): used
# by `WebhookNotifier` to persist severity>=warning events as ack'able
# chat-action rows. Differs from HALT/GATE/TRADE/etc. in that operator
# action is OPTIONAL — the alert is informational. Critical-severity
# events bypass dedup AND continue to page via the webhook channel as
# before (per γ-1); they're NOT routed through ALERT, since paging-grade
# urgency shouldn't sit in a queue waiting to be ack'd.
VALID_KINDS = frozenset(
    {"HALT", "GATE", "TRADE", "PROMOTE", "DEPRECATE", "ALERT", "PR", "PROMOTION_APPROVAL"}
)
VALID_STATUSES = frozenset({"pending", "confirmed", "denied", "expired", "consumed"})
TERMINAL_STATUSES = frozenset({"denied", "expired", "consumed"})

# What a CONFIRMED ``HALT`` action really does, for every producer's text
# (``sibyl risk halt``, the Telegram message, the consumer's outcome + log).
# ``risk/halt_consumer.py`` writes ONE global IPC sentinel, whatever strategy
# or domain the payload names. Only the OCaml sibyl-dx traders read it
# (``ocaml/lib/trading/trader.ml`` polls it each cycle and trips its kill
# switch); no Python code reads it, so the ``sibyl run`` books (LiveTrader)
# and the copy trader keep trading. Kept here, not in the consumer, so the
# Telegram poller need not import ``sibyl.risk``. The reader set is pinned by
# ``tests/unit/risk/test_halt_answers_honest.py``.
HALT_EFFECT = "dx_traders_only"
HALT_EFFECT_NOTE = (
    "GLOBAL IPC halt (/tmp/sibyl-dx/halt.json), whatever strategy is named: it stops "
    "the OCaml sibyl-dx traders, which poll it each cycle. No Python trader reads it, "
    "so it does not stop the `sibyl run` books or the copy trader"
)

# Cumulative-per-session bookkeeping for trade approvals lives in the
# payload of confirmed TRADE rows; A4 reads them via session_id index.
DEFAULT_EXPIRES_SECONDS = 300  # 5 min — overridden per-call


@dataclass
class ChatAction:
    """A row in chat_actions, post-deserialization."""

    action_id: int
    kind: str
    payload: dict[str, Any]
    requested_by: str
    requested_at: datetime
    expires_at: datetime
    status: str
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    consumed_at: datetime | None = None
    consumed_outcome: dict[str, Any] | None = None
    telegram_message_id: str | None = None
    session_id: str | None = None

    @classmethod
    def from_row(cls, row: tuple[Any, ...]) -> ChatAction:
        return cls(
            action_id=row[0],
            kind=row[1],
            payload=row[2] if isinstance(row[2], dict) else json.loads(row[2] or "{}"),
            requested_by=row[3],
            requested_at=row[4],
            expires_at=row[5],
            status=row[6],
            resolved_at=row[7],
            resolved_by=row[8],
            consumed_at=row[9],
            consumed_outcome=(
                row[10] if row[10] is None or isinstance(row[10], dict) else json.loads(row[10])
            ),
            telegram_message_id=row[11],
            session_id=row[12],
        )

    @property
    def is_expired(self) -> bool:
        return datetime.now(UTC) >= self.expires_at and self.status == "pending"


_COLUMNS = (
    "action_id, kind, payload, requested_by, requested_at, expires_at, "
    "status, resolved_at, resolved_by, consumed_at, consumed_outcome, "
    "telegram_message_id, session_id"
)


class ChatActions:
    """Thin CRUD wrapper around the ``chat_actions`` table.

    Optional ``event_hook`` lets in-process callers fan out state
    transitions to a live-update bus (e.g. the portal's ``LiveEventBus``).
    Hook is invoked AFTER the SQL transition succeeds; failures are
    swallowed so a broken consumer never breaks the SQL write path.

    Cross-process fan-out (CLI ``sibyl chatops resolve`` running in a
    subprocess) is not handled here — that requires PG ``LISTEN/NOTIFY``
    or a shared bus, both deferred per the integration plan. Browser
    clients fall back to 30s polling for those transitions.
    """

    def __init__(self, *, event_hook: EventHook | None = None) -> None:
        self._db = get_db()
        self._event_hook = event_hook

    def _emit(self, **fields: Any) -> None:
        """Fire the event hook if one is wired up. Best-effort."""
        if self._event_hook is None:
            return
        try:
            self._event_hook({"event": "chat_action_state_change", **fields})
        except Exception:  # noqa: BLE001 — never break SQL path on a hook bug
            logger.warning("chat_actions event_hook raised", exc_info=True)

    # ---- producer side -----------------------------------------------

    def request(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        requested_by: str | None = None,
        expires_in_seconds: int = DEFAULT_EXPIRES_SECONDS,
        session_id: str | None = None,
    ) -> int:
        """Create a pending action; return action_id."""
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r} (valid: {sorted(VALID_KINDS)})")
        if not isinstance(payload, dict):
            raise TypeError(f"payload must be dict, got {type(payload).__name__}")
        if expires_in_seconds <= 0:
            raise ValueError(f"expires_in_seconds must be > 0, got {expires_in_seconds}")
        requested_by = requested_by or _default_requester()
        expires_at = datetime.now(UTC) + timedelta(seconds=expires_in_seconds)
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chat_actions "
                "(kind, payload, requested_by, expires_at, session_id) "
                "VALUES (%s, %s::jsonb, %s, %s, %s) RETURNING action_id",
                (kind, json.dumps(payload), requested_by, expires_at, session_id),
            )
            (action_id,) = cur.fetchone()
            logger.info(
                "chat-action requested: id=%d kind=%s expires_in=%ds session=%s",
                action_id,
                kind,
                expires_in_seconds,
                session_id or "(none)",
            )
            return int(action_id)

    def request_alert(
        self,
        event_type: str,
        message: str,
        severity: str,
        *,
        details: dict[str, Any] | None = None,
        expires_in_seconds: int = DEFAULT_EXPIRES_SECONDS,
    ) -> int | None:
        """Open an ALERT-kind chat action for a webhook-fired event.

        Companion to `WebhookNotifier.notify()`: when an alert fires at
        severity>=warning, this method persists it as an ack'able row so
        the chatops portal can render + the operator can acknowledge.

        Returns the new ``action_id`` on success; ``None`` if the
        underlying ``request()`` failed (PG outage, dedup elsewhere) so
        callers can swallow without breaking the original webhook path.

        Tier-2 audit γ-2 (2026-05-21).
        """
        payload = {
            "event_type": event_type,
            "message": message,
            "severity": severity,
            "details": details or {},
        }
        try:
            return self.request(
                "ALERT",
                payload,
                requested_by="webhook",
                expires_in_seconds=expires_in_seconds,
            )
        except Exception as exc:  # noqa: BLE001 — never break the webhook path on a chat-action failure
            logger.warning("request_alert failed: %s", exc)
            return None

    def get(self, action_id: int) -> ChatAction | None:
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM chat_actions WHERE action_id=%s",
                (action_id,),
            )
            row = cur.fetchone()
            return ChatAction.from_row(row) if row else None

    def record_auto_executed(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        actor: str | None = None,
        outcome: dict[str, Any] | None = None,
    ) -> int:
        """Record an action that already executed autonomously.

        Inserts directly with status='consumed' so the row appears in
        the portal's "Recent" list (alongside operator-confirmed +
        denied actions) but never blocks on operator approval and never
        gets delivered to Telegram (the poller filters status='pending').

        Used by tournament auto-promote (Stage 3b strict-gate path) and
        the supervisor retrainer's deploy step (P0-7) so operators see
        post-hoc visibility into autonomous decisions without needing
        to migrate the chat_actions schema for an ``auto_executed``
        status. The marker lives in ``consumed_outcome.auto_executed``
        which the portal can render distinctly if it wants.

        Returns the new action_id. Best-effort — failures bubble; the
        caller is expected to wrap this in try/except so a chat-actions
        outage doesn't block the actual auto-promote.
        """
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r} (valid: {sorted(VALID_KINDS)})")
        if not isinstance(payload, dict):
            raise TypeError(f"payload must be dict, got {type(payload).__name__}")
        actor = actor or _default_requester()
        merged_outcome = {"auto_executed": True, **(outcome or {})}
        outcome_json = json.dumps(merged_outcome)
        # Set expires_at to requested_at (already-resolved) so the
        # poller's `expires_at > now()` filter never picks this up.
        # Use a fixed past timestamp via SQL instead of computing here
        # so a clock skew can't make the row briefly look pending.
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chat_actions "
                "(kind, payload, requested_by, expires_at, status, "
                " resolved_at, resolved_by, consumed_at, consumed_outcome) "
                "VALUES (%s, %s::jsonb, %s, now(), 'consumed', "
                "        now(), %s, now(), %s::jsonb) "
                "RETURNING action_id",
                (kind, json.dumps(payload), actor, actor, outcome_json),
            )
            (action_id,) = cur.fetchone()
            logger.info(
                "chat-action auto-executed: id=%d kind=%s actor=%s outcome=%s",
                action_id,
                kind,
                actor,
                merged_outcome,
            )
        self._emit(action_id=action_id, status="consumed", auto_executed=True, kind=kind)
        return int(action_id)

    def record_promotion_approval(
        self,
        domain: str,
        *,
        model_id: str | None,
        approved_by: str | None = None,
        payload_extra: dict[str, Any] | None = None,
    ) -> int:
        """Record an operator's shadow→live promotion approval for a domain.

        This is the producer for the ``PROMOTION_APPROVAL`` kind that
        :func:`sibyl.monitoring.paper_soak._approval_status` reads — the
        ADR-004 §7 / ADR-005 operator sign-off. Unlike :meth:`request`,
        nothing is waiting on Telegram: running ``sibyl model
        promote-from-shadow <domain>`` IS the approval, so the row is
        inserted already ``confirmed`` (the canonical "operator said yes"
        terminal status), with ``resolved_by`` = the operator and
        ``expires_at`` = now so the poller's ``expires_at > now()`` filter
        never delivers it.

        Distinct from :meth:`record_auto_executed` (status ``consumed``,
        ``auto_executed=True``): this is a *human* decision, so it carries
        no auto-executed marker and uses ``confirmed`` — which paper_soak
        treats as ``approval='approved'``.

        ``payload`` carries the soak evidence at approval time (verdict,
        clock, settlement count, reconciliation) so the audit trail shows
        exactly what was approved. Returns the new ``action_id``.
        """
        approved_by = approved_by or _default_requester()
        payload: dict[str, Any] = {"domain": domain, "model_id": model_id}
        if payload_extra:
            payload.update(payload_extra)
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chat_actions "
                "(kind, payload, requested_by, expires_at, status, "
                " resolved_at, resolved_by) "
                "VALUES ('PROMOTION_APPROVAL', %s::jsonb, %s, now(), 'confirmed', "
                "        now(), %s) "
                "RETURNING action_id",
                (json.dumps(payload), approved_by, approved_by),
            )
            (action_id,) = cur.fetchone()
            logger.info(
                "promotion approved: id=%d domain=%s model_id=%s by=%s",
                action_id,
                domain,
                model_id,
                approved_by,
            )
        self._emit(
            action_id=action_id,
            status="confirmed",
            kind="PROMOTION_APPROVAL",
            domain=domain,
        )
        return int(action_id)

    # ---- resolver side (telegram_poller button tap → confirm/deny) ----

    def confirm(
        self,
        action_id: int,
        *,
        resolved_by: str | None = None,
        consumed_outcome: dict[str, Any] | None = None,
    ) -> None:
        """User tapped CONFIRM. Atomic: only succeeds if still pending."""
        self._resolve(action_id, "confirmed", resolved_by, consumed_outcome)

    def deny(
        self,
        action_id: int,
        *,
        resolved_by: str | None = None,
        consumed_outcome: dict[str, Any] | None = None,
    ) -> None:
        """User tapped DENY. Same atomicity guarantee as confirm."""
        self._resolve(action_id, "denied", resolved_by, consumed_outcome)

    def _resolve(
        self,
        action_id: int,
        new_status: str,
        resolved_by: str | None,
        consumed_outcome: dict[str, Any] | None,
    ) -> None:
        if new_status not in {"confirmed", "denied"}:
            raise ValueError(f"_resolve only accepts confirmed|denied, got {new_status!r}")
        resolved_by = resolved_by or _default_requester()
        outcome_json = json.dumps(consumed_outcome) if consumed_outcome is not None else None
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE chat_actions SET status=%s, resolved_at=now(), "
                "resolved_by=%s, consumed_outcome=%s::jsonb "
                "WHERE action_id=%s AND status='pending' AND expires_at > now()",
                (new_status, resolved_by, outcome_json, action_id),
            )
            if cur.rowcount == 0:
                # Could be: already resolved, expired, or doesn't exist.
                # Surface the cause for log-readability.
                cur.execute(
                    "SELECT status, expires_at FROM chat_actions WHERE action_id=%s",
                    (action_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise KeyError(f"action {action_id} not found")
                status, expires_at = row
                raise RuntimeError(
                    f"action {action_id} cannot be resolved: status={status!r}, "
                    f"expires_at={expires_at} (now={datetime.now(UTC)})"
                )
            logger.info("chat-action %d resolved: %s by=%s", action_id, new_status, resolved_by)
        self._emit(action_id=action_id, status=new_status, resolved_by=resolved_by)

    # ---- consumer side (producer reads result) ----------------------

    def pending(
        self,
        *,
        kinds: Iterable[str] | None = None,
        limit: int = 50,
    ) -> list[ChatAction]:
        """Return non-expired pending actions of given kinds."""
        kind_filter = list(kinds) if kinds is not None else sorted(VALID_KINDS)
        for k in kind_filter:
            if k not in VALID_KINDS:
                raise ValueError(f"invalid kind: {k!r}")
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM chat_actions "
                f"WHERE status='pending' AND kind = ANY(%s) AND expires_at > now() "
                f"ORDER BY requested_at ASC LIMIT %s",
                (kind_filter, limit),
            )
            return [ChatAction.from_row(r) for r in cur.fetchall()]

    def consumable(
        self,
        *,
        kinds: Iterable[str] | None = None,
        limit: int = 50,
    ) -> list[ChatAction]:
        """Resolved (confirmed|denied) actions the producer hasn't acted on yet."""
        kind_filter = list(kinds) if kinds is not None else sorted(VALID_KINDS)
        for k in kind_filter:
            if k not in VALID_KINDS:
                raise ValueError(f"invalid kind: {k!r}")
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM chat_actions "
                f"WHERE status IN ('confirmed', 'denied') AND kind = ANY(%s) "
                f"ORDER BY resolved_at ASC LIMIT %s",
                (kind_filter, limit),
            )
            return [ChatAction.from_row(r) for r in cur.fetchall()]

    def mark_consumed(
        self,
        action_id: int,
        *,
        outcome: dict[str, Any] | None = None,
    ) -> None:
        """Producer says it's done — prevents double-action on retry."""
        outcome_json = json.dumps(outcome) if outcome is not None else None
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE chat_actions SET status='consumed', consumed_at=now(), "
                "consumed_outcome=COALESCE(%s::jsonb, consumed_outcome) "
                "WHERE action_id=%s AND status IN ('confirmed', 'denied')",
                (outcome_json, action_id),
            )
            if cur.rowcount == 0:
                raise RuntimeError(
                    f"action {action_id} not in (confirmed|denied) state — cannot consume"
                )
            logger.info("chat-action %d consumed", action_id)
        self._emit(action_id=action_id, status="consumed")

    def set_telegram_message_id(self, action_id: int, message_id: str) -> None:
        """Stamp the Telegram message_id after a successful sendMessage.

        Idempotent — only writes if the row currently has NULL, so a
        retry after a partial failure (HTTP succeeded, DB write didn't)
        won't overwrite the recorded id.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE chat_actions SET telegram_message_id=%s "
                "WHERE action_id=%s AND telegram_message_id IS NULL",
                (str(message_id), action_id),
            )
            if cur.rowcount == 0:
                logger.debug(
                    "set_telegram_message_id: action %d already had a message_id "
                    "(or doesn't exist) — skipping",
                    action_id,
                )

    def undelivered_pending(
        self,
        *,
        kinds: Iterable[str] | None = None,
        limit: int = 50,
    ) -> list[ChatAction]:
        """Pending actions whose telegram_message_id is still NULL.

        Drives the delivery side of the Telegram poller — once an action
        has been sent and the message_id stamped, it falls out of this
        feed. Same filtering rules as :meth:`pending`.
        """
        kind_filter = list(kinds) if kinds is not None else sorted(VALID_KINDS)
        for k in kind_filter:
            if k not in VALID_KINDS:
                raise ValueError(f"invalid kind: {k!r}")
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM chat_actions "
                f"WHERE status='pending' AND kind = ANY(%s) AND expires_at > now() "
                f"AND telegram_message_id IS NULL "
                f"ORDER BY requested_at ASC LIMIT %s",
                (kind_filter, limit),
            )
            return [ChatAction.from_row(r) for r in cur.fetchall()]

    def expire_pending(self) -> int:
        """Sweep expired pending rows. Returns count of rows transitioned."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE chat_actions SET status='expired', resolved_at=now() "
                "WHERE status='pending' AND expires_at <= now()"
            )
            n = cur.rowcount
            if n > 0:
                logger.info("expired %d pending chat-actions", n)
        if n > 0:
            self._emit(status="expired", swept_count=int(n))
        return int(n)

    # ---- session-scoped helpers (A4 trade approval) -----------------

    def session_cumulative_notional(
        self,
        session_id: str,
        *,
        kind: str = "TRADE",
    ) -> float:
        """Sum payload['notional_usd'] across confirmed actions in a session.

        Used by the A4 trade-approval gate to decide whether a new trade
        is over the cumulative threshold for this session. Only counts
        CONFIRMED (or already-consumed) trades; pending and denied
        contribute zero.
        """
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r}")
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(CAST(payload->>'notional_usd' AS DOUBLE PRECISION)), 0.0) "
                "FROM chat_actions "
                "WHERE session_id=%s AND kind=%s AND status IN ('confirmed', 'consumed')",
                (session_id, kind),
            )
            (total,) = cur.fetchone()
            return float(total or 0.0)

    def list_recent(
        self,
        *,
        session_id: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[ChatAction]:
        """Read-only query for status/audit/digest."""
        clauses = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = %s")
            params.append(session_id)
        if kind is not None:
            if kind not in VALID_KINDS:
                raise ValueError(f"invalid kind: {kind!r}")
            clauses.append("kind = %s")
            params.append(kind)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM chat_actions {where} ORDER BY requested_at DESC LIMIT %s",
                (*params, limit),
            )
            return [ChatAction.from_row(r) for r in cur.fetchall()]


def _default_requester() -> str:
    """Stable id for log audit: ``host:pid:user``."""
    host = socket.gethostname()
    pid = os.getpid()
    user = os.environ.get("USER") or "unknown"
    return f"{host}:{pid}:{user}"
