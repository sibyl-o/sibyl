"""Multi-agent task dispatch — PG-backed durable queue.

A "dispatcher" Claude session enqueues self-contained sub-task briefs;
worker sessions (one or more) claim them atomically via
``SELECT ... FOR UPDATE SKIP LOCKED``, execute in an isolated git
worktree, open a PR, and write the result back.

Shape parallels :mod:`sibyl.research.queue` (migration 008) and
:mod:`sibyl.chat_ops.actions` (migration 009/010). All three queues
share the same primitive: ``BIGSERIAL`` id + JSONB payload + status
enum + atomic claim + ``pg_notify`` trigger for dashboard fan-out.
"""

from sibyl.dispatch.queue import (
    TERMINAL_STATUSES,
    VALID_STATUSES,
    DispatchQueue,
    DispatchTask,
)

__all__ = ["DispatchQueue", "DispatchTask", "TERMINAL_STATUSES", "VALID_STATUSES"]
