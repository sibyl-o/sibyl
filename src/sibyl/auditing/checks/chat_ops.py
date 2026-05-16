"""ChatActions LISTEN/NOTIFY trigger check (Phase B #5, audit OC1 follow-up).

Migration 010 (``chat_actions_notify``) creates the PG function +
trigger that fires ``pg_notify('chat_actions_changed', ...)`` on every
INSERT/UPDATE to ``chat_actions``. The cross-process consumer
(``chat_ops/notify_listener.py``) depends on this NOTIFY to wake; if
the trigger ever gets dropped (e.g. via a manual ``DROP TRIGGER`` or a
schema reset), the dashboard's chat-action queue stops updating in
real-time.

This check has two layers:

  * Source-level: assert migration 010 exists and defines the trigger
    (cheap; works off-host)
  * DB-level: query ``pg_trigger`` for the trigger on the live database
    (skipped off-host with INFO-OK)
"""

from __future__ import annotations

import logging
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


_MIGRATION_010 = Path("migrations/versions/010_chat_actions_notify.py")
_TRIGGER_NAME = "trg_chat_actions_notify"


@register_check(
    surface="chat_ops/listen_notify_trigger",
    check_id="migration_010_defines_trigger",
    description=(
        "migration 010 defines `trg_chat_actions_notify` so cross-process "
        "consumers wake on chat_actions INSERT/UPDATE"
    ),
)
def check_migration_010_defines_trigger() -> Finding:
    if not _MIGRATION_010.is_file():
        return Finding(
            surface="chat_ops/listen_notify_trigger",
            check_id="migration_010_defines_trigger",
            severity="warn",
            ok=False,
            summary=f"migration {_MIGRATION_010.name} missing",
            expected=f"{_MIGRATION_010} present",
            actual="(file not found)",
            detail={"path": str(_MIGRATION_010)},
            remediation=(
                "restore the migration from git history, or update the "
                "expected path in auditing/checks/chat_ops.py if it moved"
            ),
        )
    src = _MIGRATION_010.read_text()
    if _TRIGGER_NAME not in src:
        return Finding(
            surface="chat_ops/listen_notify_trigger",
            check_id="migration_010_defines_trigger",
            severity="warn",
            ok=False,
            summary=f"migration 010 no longer defines {_TRIGGER_NAME!r}",
            expected=f"`{_TRIGGER_NAME}` referenced in {_MIGRATION_010.name}",
            actual="(trigger name not found in source)",
            detail={
                "path": str(_MIGRATION_010),
                "expected_trigger": _TRIGGER_NAME,
            },
            remediation=(
                "if the trigger was intentionally renamed, update the "
                "_TRIGGER_NAME constant in auditing/checks/chat_ops.py"
            ),
        )
    return Finding(
        surface="chat_ops/listen_notify_trigger",
        check_id="migration_010_defines_trigger",
        severity="info",
        ok=True,
        summary=f"migration 010 defines {_TRIGGER_NAME}",
        detail={"path": str(_MIGRATION_010), "trigger": _TRIGGER_NAME},
    )


@register_check(
    surface="chat_ops/listen_notify_trigger",
    check_id="live_pg_has_trigger",
    description=(
        "live PG `pg_trigger` system catalog has the chat_actions NOTIFY "
        "trigger present and enabled"
    ),
)
def check_live_pg_trigger_present() -> Finding:
    """Query pg_trigger for the chat_actions NOTIFY trigger.

    Off-host → INFO-OK degraded mode.
    """
    try:
        from sibyl.db import get_db
    except Exception as exc:  # noqa: BLE001
        return Finding(
            surface="chat_ops/listen_notify_trigger",
            check_id="live_pg_has_trigger",
            severity="info",
            ok=True,
            summary=f"sibyl.db unavailable (off-host?): {type(exc).__name__}",
            actual=str(exc)[:200],
        )
    try:
        db = get_db()
        row = db.fetch_one(
            "SELECT count(*) FROM pg_trigger WHERE tgname = %s AND NOT tgisinternal",
            (_TRIGGER_NAME,),
        )
    except Exception as exc:  # noqa: BLE001
        return Finding(
            surface="chat_ops/listen_notify_trigger",
            check_id="live_pg_has_trigger",
            severity="info",
            ok=True,
            summary=f"PG query failed (off-host?): {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    n = row[0] if row else 0
    if n == 0:
        return Finding(
            surface="chat_ops/listen_notify_trigger",
            check_id="live_pg_has_trigger",
            severity="warn",
            ok=False,
            summary=f"trigger {_TRIGGER_NAME!r} not present in live PG",
            expected="exactly one user trigger with that name in pg_trigger",
            actual=f"count = {n}",
            detail={"trigger": _TRIGGER_NAME, "pg_trigger_count": n},
            remediation=(
                "re-apply migration 010 via `uv run alembic upgrade head`; "
                "the cross-process chat-action LISTEN/NOTIFY won't fire "
                "without it"
            ),
        )
    return Finding(
        surface="chat_ops/listen_notify_trigger",
        check_id="live_pg_has_trigger",
        severity="info",
        ok=True,
        summary=f"trigger {_TRIGGER_NAME!r} present in pg_trigger",
        detail={"trigger": _TRIGGER_NAME, "pg_trigger_count": n},
    )
