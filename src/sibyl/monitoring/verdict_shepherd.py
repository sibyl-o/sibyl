"""Verdict Shepherd — the RSI verdict -> staged, reviewable decision loop.

See ``docs/superpowers/specs/2026-08-31-verdict-shepherd-design.md`` (v2, F6)
for the full design this module implements. **This file is a SKELETON** laid
down by Task 4 (`shepherd_store.py`'s companion): every function below raises
``NotImplementedError`` and is filled in by a LATER task in the sequencing
map (`docs/superpowers/sdd/2026-08-31-verdict-shepherd-m1/progress.md`,
Wave 2/3). Later tasks EDIT this file in place — never create a second
`verdict_shepherd.py` or move a stub elsewhere.

Composes:

* :mod:`sibyl.monitoring.shepherd_store` — ``Identity``/``ShepherdJob``/
  ``Adjudication``/``eligible()`` (Task 4, this wave).
* the context pack + memo draft (design §3.2, Task 5/6) via
  **``sibyl.claude_cli.ClaudeCliClient(bare=True, cwd=<fresh tmpdir>)``** —
  the ONLY sanctioned runtime; never
  ``sibyl.learning.claude_print_invoker.call_llm``.
* the draft-PR writer touching only ``docs/adjudications/<campaign>/
  <verdict-id>.md`` (design §3.3, Task 7).
* :class:`sibyl.monitoring.verdict_transport.TelegramTransport` for paging
  (design §3.4, Task 8) — the sanctioned wrapper around
  :func:`sibyl.chat_ops.telegram_sender.send_telegram_text` (``parse_mode=None``;
  bare ``send_telegram_text`` defaults Markdown ON and REJECTS
  underscore-bearing headlines like ``terminal_non_powerable`` — the
  transport module documents this), informational only, never the
  inline-keyboard path.
* the merged-PR adjudication poll writing
  :class:`sibyl.monitoring.shepherd_store.Adjudication` rows (design §3.5,
  Task 9).

Authority (design §3.6, unchanged by anything in this file): draft memo, open
draft PR, page, refresh an open PR are the agent's. Marking a PR ready,
filling the decision block, and merging are the OPERATOR's, always. Nothing
in this module may call ``gh pr merge``, pass ``--ready``, create a research
ticket, launch an experiment, or edit a pre-registration.
"""

from __future__ import annotations

from typing import Any


def draft_memo(*args: Any, **kwargs: Any) -> Any:
    """Assemble the deterministic context pack (design §3.2: verdict row +
    artifact JSON(s) + governing pre-registration docs + prior adjudication
    ledger rows for the campaign, sha256/byte-logged, byte-budgeted) and
    draft the adjudication memo via a bare ``ClaudeCliClient`` turn. Runs the
    post-assembly marker tripwire and the memo lint (design §3.3.5) before
    returning. Filled by Task 5/6.
    """
    raise NotImplementedError


def open_adjudication_pr(*args: Any, **kwargs: Any) -> Any:
    """Open the draft PR touching ``docs/adjudications/<campaign>/
    <verdict-id>.md`` and nothing else (design §3.3), then append the
    :class:`~sibyl.monitoring.shepherd_store.ShepherdJob` row that records it
    (crash-between-create-and-append is recovered by a deterministic
    branch/path existence check, never a second PR). Filled by Task 7.
    """
    raise NotImplementedError


def refresh_pr(*args: Any, **kwargs: Any) -> Any:
    """Per-question coalescing (design §3.1): while a job for a
    ``(campaign, outcome)`` pair is OPEN, a new eligible verdict of the same
    pair updates that PR (comment + memo refresh) instead of opening a
    second one. Filled by Task 7/8.
    """
    raise NotImplementedError


def page(*args: Any, **kwargs: Any) -> Any:
    """One informational Telegram page (design §3.4) via
    ``verdict_transport.TelegramTransport`` — the sanctioned wrapper around
    ``send_telegram_text`` (``parse_mode=None``; bare ``send_telegram_text``
    defaults Markdown ON and REJECTS underscore-bearing headlines like
    ``terminal_non_powerable``) — PR link + option labels as plain text. The
    page counter in the job row increments ONLY on a confirmed send. Filled
    by Task 8.
    """
    raise NotImplementedError


def maybe_repage(*args: Any, **kwargs: Any) -> Any:
    """Exactly one re-page at the 24h mark for a still-unadjudicated job,
    coalesced on verdict identity — never a third
    (:class:`sibyl.monitoring.shepherd_store.PageCapExceeded` enforces the
    cap in the store; this is the caller that respects it). Filled by
    Task 8.
    """
    raise NotImplementedError


def poll_merged_adjudications(*args: Any, **kwargs: Any) -> Any:
    """``gh pr list --state merged`` scoped to ``docs/adjudications/``;
    parse each newly merged PR's fenced decision block and append an
    :class:`~sibyl.monitoring.shepherd_store.Adjudication` row (design §3.5).
    A malformed block appends a ``decision="parse_error"`` row and pages —
    never a silent skip. A PR closed without merging appends a
    ``decision="withdrawn"`` row. Filled by Task 9.
    """
    raise NotImplementedError


def tick(*args: Any, **kwargs: Any) -> Any:
    """One shepherd cycle: read eligible verdicts -> draft/open/refresh PRs
    -> page/repage -> poll merged adjudications. The exit-contract truth
    table (0 clean / 42 detection / 1 breakage) lives on the CLI wrapper
    (Task 10a/10b), not in this function's return value. Filled by
    Task 10a.
    """
    raise NotImplementedError


def pending_summary(*args: Any, **kwargs: Any) -> Any:
    """Read-only projection of pending unadjudicated verdicts for the
    touchpoint annotation (design §7): the launch tooling prints this
    inline before launching anything. Must be fail-open — on any error,
    callers print "verdict annotation unavailable" and proceed; a launch
    must never be blocked by this function. Filled by Task 11.
    """
    raise NotImplementedError
