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

import os
import shutil
import tempfile
from collections.abc import Callable
from typing import Any

from sibyl.claude_cli import ClaudeCliClient
from sibyl.monitoring.shepherd_memo import (
    MemoLintError,
    build_prompt,
    lint_memo,
    verdict_outcome_from_pack,
)
from sibyl.monitoring.shepherd_pack import Pack

#: Model handed to `ClaudeCliClient.messages.create(model=...)` for the
#: bare drafting turn. `_CliResponse.model` (see `claude_cli.py`) simply
#: echoes this back — it is not the CLI's own self-reported identity — so
#: this constant IS `draft_memo`'s "model_id" for the production path.
#: Matches the default already used by another bare-mode caller in this
#: repo (`research/rsi_experiment/generators.py`'s `model: str =
#: "claude-sonnet-5"`).
_DRAFT_MODEL = "claude-sonnet-5"

#: A full adjudication memo carries six required sections (Fired Criterion,
#: Failure Analysis, 2-4 Options each with a diff block + §9 status line,
#: a Consequences table, a Recommendation) plus the reproduced decision
#: block — comfortably larger than the short structured-output replies
#: elsewhere in this codebase. No spec value is pinned; chosen with
#: headroom rather than reusing a budget sized for a one-line reply.
_DRAFT_MAX_TOKENS = 8192

#: Signature of the drafting call `draft_memo` needs: a prompt string in,
#: an object with `.content[0].text` and `.model` out — the exact shape of
#: `sibyl.claude_cli._CliResponse`/`_CliTextBlock`. Kept as `Any` rather than
#: importing the private dataclass as a type: the injected-fake seam (tests)
#: and the real `ClaudeCliClient.messages.create(...)` path both produce
#: objects of that shape, but neither is obligated to BE that exact class.
_Invoke = Callable[[str], Any]


def _real_invoke(pack: Pack) -> tuple[str, str]:
    """The `invoke=None` production path (design §3.2/§3.3, Task 7):
    extend the CLI timeout to 600s for the duration of ONE bare-mode
    ``ClaudeCliClient`` turn (initial draft + at most one lint retry share
    the SAME client/tmpdir — a fresh client per attempt would be wasteful
    and is not what the brief describes), in a fresh empty non-repo tmpdir,
    then draft + lint + retry via `_draft_with`.

    Env var save/restore and tmpdir removal both happen in ``finally`` —
    on the success path AND on any exception (a lint-retry exhaustion
    raising :class:`~sibyl.monitoring.shepherd_memo.MemoLintError`, a
    ``ClaudeCliClient`` runtime failure propagating un-caught — M1 has no
    Ollama fallback, so a runtime failure RAISES — or ``tempfile.mkdtemp``
    itself failing, e.g. a full ``/tmp``, a real gmk precedent). Both the
    env-var SET and ``mkdtemp`` happen INSIDE the ``try`` (Ruling 12,
    fix round 1): either one raising before this function did its own
    bookkeeping must not leak the "600" override into the parent
    process — ``tmpdir`` is declared ``None`` first and the ``finally``
    null-guards its cleanup so a ``mkdtemp`` failure (nothing to remove)
    still restores the env var correctly.

    **Residual, not fixed here (frozen artifact):** ``ClaudeCliClient``'s
    own bare-mode turn guarantee only fires when the CLI's JSON envelope
    reports ``num_turns`` and it is ``!= 1``; a MISSING ``num_turns`` key
    does not raise. This function inherits that gap as-is — recorded per
    the brief, `src/sibyl/claude_cli.py` is a sha-pinned RSI instrument
    this task may not edit.
    """
    old_timeout = os.environ.get("SIBYL_CLAUDE_CLI_TIMEOUT")
    tmpdir: str | None = None
    try:
        os.environ["SIBYL_CLAUDE_CLI_TIMEOUT"] = "600"
        tmpdir = tempfile.mkdtemp(prefix="shepherd-")
        # strict_budget=True (Ruling 12, fix round 1): a max_tokens-truncated
        # reply is unambiguously a harness fault for THIS caller — it must
        # raise in `ClaudeCliClient._parse_response` rather than rely on
        # `lint_memo` probabilistically catching a truncated decision fence
        # (a truncation could just as easily land mid-memo, before the fence,
        # and lint clean on a body that's silently missing its tail).
        client = ClaudeCliClient(bare=True, cwd=tmpdir, strict_budget=True)

        def _call(prompt: str) -> Any:
            return client.messages.create(
                model=_DRAFT_MODEL,
                max_tokens=_DRAFT_MAX_TOKENS,
                messages=[{"role": "user", "content": prompt}],
            )

        return _draft_with(_call, pack)
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if old_timeout is None:
            os.environ.pop("SIBYL_CLAUDE_CLI_TIMEOUT", None)
        else:
            os.environ["SIBYL_CLAUDE_CLI_TIMEOUT"] = old_timeout


def _append_violations(prompt: str, violations: list[str]) -> str:
    lines = [
        prompt,
        "",
        "## Lint violations in your previous draft",
        "",
        "The memo above failed the following checks. Redraft the FULL memo "
        "(all required sections plus the decision block, reproduced "
        "verbatim) fixing every one of these:",
        "",
    ]
    lines.extend(f"- {v}" for v in violations)
    return "\n".join(lines)


def _draft_with(call: _Invoke, pack: Pack) -> tuple[str, str]:
    """Draft, lint, and — on a lint failure — retry exactly once with the
    first pass's violations appended to the prompt (design §3.3.5: "Lint
    failure -> one retry -> ERROR"). `call` is never wrapped in a
    try/except: a runtime failure from either attempt propagates as-is
    (M1: no Ollama fallback)."""
    outcome = verdict_outcome_from_pack(pack)
    prompt = build_prompt(pack)

    resp = call(prompt)
    text = resp.content[0].text
    model_id = resp.model
    violations = lint_memo(text, verdict_outcome=outcome)
    if not violations:
        return text, model_id

    retry_prompt = _append_violations(prompt, violations)
    resp2 = call(retry_prompt)
    text2 = resp2.content[0].text
    model_id2 = resp2.model
    violations2 = lint_memo(text2, verdict_outcome=outcome)
    if violations2:
        raise MemoLintError(violations2)
    return text2, model_id2


def draft_memo(pack: Pack, *, invoke: _Invoke | None = None) -> tuple[str, str]:
    """Draft one verdict's adjudication memo and return ``(memo_text,
    model_id)`` (design §3.2/§3.3).

    Builds the deterministic prompt via
    :func:`~sibyl.monitoring.shepherd_memo.build_prompt` (the context pack
    itself — verdict row, artifact JSON(s), governing pre-registration
    docs, prior adjudication ledger rows — was already assembled,
    byte-budgeted, and tripwire-scanned by
    :func:`~sibyl.monitoring.shepherd_pack.assemble`; nothing here
    re-reads or re-scans it), calls the drafting turn, and lints the reply
    via :func:`~sibyl.monitoring.shepherd_memo.lint_memo` (design §3.3.5)
    with ONE retry (violations appended to the prompt) before raising
    :class:`~sibyl.monitoring.shepherd_memo.MemoLintError`.

    ``invoke`` is the test seam: ``None`` (the production default) drafts
    via a REAL bare-mode ``ClaudeCliClient`` turn — see `_real_invoke` for
    the exact env/tmpdir lifecycle (env var set to extend the CLI timeout
    to 600s, a fresh empty non-repo tmpdir via ``cwd``, both restored in a
    ``finally``). A caller-supplied ``invoke`` bypasses all of that and is
    called directly with the prompt string, standing in for
    ``client.messages.create(...)`` — it must return an object shaped like
    ``sibyl.claude_cli._CliResponse`` (``.content[0].text``, ``.model``),
    the same shape the production path consumes.

    A runtime failure — from either the initial call or the retry — is
    never caught here: M1 has no Ollama (or any other) fallback, so it
    RAISES straight through to the caller.
    """
    if invoke is not None:
        return _draft_with(invoke, pack)
    return _real_invoke(pack)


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
