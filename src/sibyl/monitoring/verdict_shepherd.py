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
  <verdict-id>.md`` (design §3.3, Task 8).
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

import base64
import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sibyl.claude_cli import ClaudeCliClient
from sibyl.monitoring.shepherd_memo import (
    DecisionBlock,
    MemoLintError,
    ParseError,
    build_prompt,
    lint_memo,
    parse_decision_block,
    verdict_identity_from_pack,
    verdict_outcome_from_pack,
)
from sibyl.monitoring.shepherd_pack import Pack, assemble
from sibyl.monitoring.shepherd_store import (
    CONFLICT_IGNORED,
    Adjudication,
    Identity,
    PageCapExceeded,
    ShepherdJob,
    ShepherdStore,
    campaign_of,
    eligible,
)
from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_scan import ack_key, row_to_verdict
from sibyl.monitoring.verdict_store import _read_records
from sibyl.monitoring.verdict_transport import TelegramTransport
from sibyl.optim.pr_writer import extract_pr_url, scrubbed_env

logger = logging.getLogger(__name__)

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

#: Repo root, resolved from this file's own location — matches the
#: established house pattern (`monitoring/scoreboard.py`,
#: `monitoring/measurement_health.py` in this SAME directory both do
#: `Path(__file__).resolve().parents[3]`). `open_adjudication_pr` needs a
#: base for `git rev-parse`/`gh pr list`/the throwaway worktree; the task-8
#: brief's pinned signature carries no `root`/`cwd` param, so this module
#: resolves its own, exactly like its neighbors do.
_REPO_ROOT = Path(__file__).resolve().parents[3]

#: `open_adjudication_pr`/`refresh_pr`'s injected subprocess seam. Same
#: shape as `sibyl.optim.pr_writer.SubprocessRunner` / `subprocess.run`
#: (`argv` INCLUDES the binary name, e.g. `["git", "add", path]` or
#: `["gh", "pr", "create", ...]`) — kept as a separate alias rather than
#: importing pr_writer's private one so this module's public seam has its
#: own name; `extract_pr_url`/`scrubbed_env` ARE reused from `pr_writer`
#: (identical need: parse a PR URL out of `gh pr create` stdout, and never
#: leak an `ANTHROPIC_API_KEY` into a `git`/`gh` child process).
RunProc = Callable[..., "subprocess.CompletedProcess[str]"]

_GIT_SUBPROC_TIMEOUT_S = 120
_GH_SUBPROC_TIMEOUT_S = 180

#: `docs/adjudications/<campaign>/<slug>.md` — the ONLY path this module's
#: PR ever touches (design §3.3/§3.6 authority boundary).
_ADJUDICATIONS_DIR = "docs/adjudications"

#: `docs/adjudications/` with a trailing slash — the prefix `poll_merged_
#: adjudications` filters `gh pr list`'s (path-filter-less) results against,
#: client-side (task-9 brief).
_ADJUDICATIONS_PREFIX = f"{_ADJUDICATIONS_DIR}/"

#: `owner/repo` slug for `read_merged_memo`'s `gh api repos/{owner}/{repo}/
#: contents/...` call (task-9 brief). Matches the established
#: hardcoded-slug convention already used elsewhere in this repo
#: (`monitoring/incident_github.py::_DEFAULT_REPO`,
#: `monitoring/incident_slack.py::_REPO`, `dispatch/worker.py::GH_REPO_SLUG`)
#: rather than re-deriving it from a git remote URL, which would need its
#: own subprocess round-trip this module has no other reason to make.
_REPO_SLUG = "sibyl-o/sibyl"

#: The refresh_pr coalescing marker (design §3.1) — and, since panel F8's
#: CN-7, the thing `refresh_pr` actually LOCATES its comment by. The prior
#: reasoning ("`--edit-last` upserts against our own last comment, which is
#: always this marker because this module is the only thing that ever posts a
#: PR comment") argued about the MODULE when `gh`'s flag is scoped to the
#: ACCOUNT: `gh pr comment --help` says *"Edit the last comment of the current
#: user"*, and on gmk that user is the operator. An operator comment posted
#: after the marker was therefore the one being rewritten. See
#: :func:`_marker_comment_id`.
_COALESCE_MARKER = "<!-- shepherd-coalesce -->"

#: 24h — both the repage threshold (paged, unrepaged, >24h) and the
#: stranded-initial threshold (never confirmed-paged, job >24h old) share
#: this one constant (task-8 brief's truth table).
_PAGE_DUE_AFTER_S = 24.0 * 3600.0

#: Any run of newlines/carriage returns/tabs/spaces — see `_one_line`.
_WHITESPACE_RUN_RE = re.compile(r"\s+")


def _one_line(text: str) -> str:
    """Collapse free text to ONE line before interpolating it into a page
    (panel F8, CN-6).

    Page bodies are line-oriented `key: value`-ish records an operator reads
    under alarm, and every free-text value on that surface comes from
    somewhere the shepherd does not control: `Verdict.headline` is built by
    `verdict_ledger`'s adapters out of artifact-JSON strings (`doc["reason"]`,
    `doc["terminal_finding"]`, `doc["detail"]`), a `ParseError.reason` quotes
    the operator's own memo, and a draft-failure reason carries an exception's
    text. A newline in any of them forges additional lines — a fake `PR: …`
    or `run=…` line reading exactly like the real ones. Collapsing whitespace
    runs to a single space makes that structurally impossible while keeping
    the message readable (the sibling structural fix, where the text IS
    parsed back into fields, is `shepherd_pack._verdict_block`'s
    `json.dumps`). Not a sanitizer for anything else: it neither escapes
    Markdown (the transport pins `parse_mode=None`) nor truncates.
    """
    return _WHITESPACE_RUN_RE.sub(" ", text).strip()


def _identity_slug(identity: Identity) -> str:
    """8-hex-char digest of the FULL identity tuple — never just
    `content_sha256` alone, so two verdicts that happened to share a content
    hash under different (run, attempt, kind) would still get distinct
    branches/filenames. `json.dumps` (not a joined string) avoids any
    delimiter-collision ambiguity between fields. Deterministic: the same
    identity always maps to the same branch/filename, so a crash-recovery
    `gh pr list --head` re-derives the exact branch a prior, interrupted
    attempt would have pushed.
    """
    payload = json.dumps(list(identity), sort_keys=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:8]


def _run_ok(
    run: RunProc, argv: list[str], *, cwd: Path | str, timeout_s: int
) -> subprocess.CompletedProcess[str]:
    """Run one `git`/`gh` argv through the injected seam and raise loudly on
    a non-zero exit — this module never swallows a failed mutation step (a
    silently-dropped `git push` or `gh pr create` would strand a memo file
    nobody can find)."""
    proc = run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=scrubbed_env(),
        timeout=timeout_s,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(argv)!r} failed: {(proc.stderr or '')[-300:].strip()}")
    return proc


def _existing_pr_url(run_git: RunProc, branch: str) -> str | None:
    """`gh pr list --head <branch> --state open --json url` — the
    CRASH-RECOVERY check `open_adjudication_pr` runs FIRST, before writing
    anything: if a prior attempt already got as far as `gh pr create` (and
    only crashed/died after), this finds that PR so it is adopted rather
    than duplicated. Real `gh pr list` output for `--json url` is a JSON
    array of `{"url": ...}` objects (`gh 2.98`, verified on this box);
    empty list -> no adoption candidate.
    """
    proc = _run_ok(
        run_git,
        ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "url"],
        cwd=_REPO_ROOT,
        timeout_s=_GH_SUBPROC_TIMEOUT_S,
    )
    rows = json.loads(proc.stdout or "[]")
    if not rows:
        return None
    return str(rows[0]["url"])


def _remove_worktree(run_git: RunProc, tmp: str) -> None:
    """Best-effort worktree teardown — never lets cleanup itself raise, and
    never trusts a test-injected `run_git` fake's reported success as proof
    the directory is actually gone. `git worktree remove` is attempted first
    (keeps git's own worktree registry consistent when `run_git` really is
    `subprocess.run`); `shutil.rmtree` then runs UNCONDITIONALLY — a fake
    `run_git` never touches the filesystem, so skipping this would leak a
    real tmpdir on every test. `git worktree prune` mops up the registry
    entry after a manual `rmtree`.
    """
    try:
        run_git(
            ["git", "worktree", "remove", "--force", tmp],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            env=scrubbed_env(),
            timeout=_GIT_SUBPROC_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001 — cleanup must never raise past this point
        pass
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        run_git(
            ["git", "worktree", "prune"],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            env=scrubbed_env(),
            timeout=_GIT_SUBPROC_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001
        pass


def _push_branch(run_git: RunProc, branch: str, *, cwd: Path | str) -> None:
    """Push the adjudication branch, HTTPS-first — the transport order
    `dispatch/worker._push_branch_inner` established for exactly this host
    reality: gmk's deploy SSH key is READ-ONLY (the first live tick,
    2026-09-01, drafted its memo successfully and then died here on
    ``git push -u origin``), while HTTPS resolves credentials through the
    host's `gh` credential helper, which is configured and push-authorized
    on every box that runs the shepherd. Token material never appears in
    argv or env — the helper is invoked by git itself.

    Order: (1) ``git push <https-url> HEAD:refs/heads/<branch>`` — no
    ``--force``, so the narrow push-then-crash retry race still fails loud
    non-fast-forward exactly as `open_adjudication_pr`'s docstring promises;
    (2) on failure, plain ``git push -u origin <branch>`` for hosts where
    SSH works and `gh` is unauthenticated. Both attempts failing raises the
    SECOND failure via `_run_ok` (fail loud, never silent)."""
    https_url = f"https://github.com/{_REPO_SLUG}.git"
    try:
        _run_ok(
            run_git,
            ["git", "push", https_url, f"HEAD:refs/heads/{branch}"],
            cwd=cwd,
            timeout_s=_GIT_SUBPROC_TIMEOUT_S,
        )
        return
    except RuntimeError as https_exc:
        # Panel F9 (7/7 legs): the HTTPS failure is the DIAGNOSTIC one — on a
        # read-only-key host the ssh fallback always fails the same way, so a
        # content failure (the non-fast-forward retry race) would otherwise
        # present as a key problem. Log the real error AND run the fallback
        # inside this except block so a second failure implicitly chains
        # (`__context__`) and both appear in one traceback.
        logger.warning(
            "HTTPS push of %s failed (%s); falling back to ssh origin", branch, https_exc
        )
        _run_ok(
            run_git,
            ["git", "push", "-u", "origin", branch],
            cwd=cwd,
            timeout_s=_GIT_SUBPROC_TIMEOUT_S,
        )


def _pr_body(*, campaign: str, outcome: str, memo_path: str) -> str:
    """Short summary + memo path + page hint — NEVER the memo (design §3.3):
    the body is not the parse source (T9's ledger writer reads the merged
    memo FILE, never the PR body — F7 Critical #1), and GitHub caps PR
    bodies at 64KB, well under a six-section memo. Deliberately never quotes
    the decision-block fence syntax itself (only describes it in prose) so
    this body can never be mistaken for a second, PR-body copy of the
    decision block.
    """
    return (
        f"Draft adjudication PR for one {campaign} {outcome} verdict.\n\n"
        f"The full memo — six required sections plus the fenced decision "
        f"block the operator fills in before merging — lives at "
        f"`{memo_path}`. This PR body is a short summary only; it is never "
        f"parsed, and it never carries the decision itself.\n\n"
        f"A Telegram page has been (or will be) sent with this PR's link. "
        f"Fill in the decision block in the file above, then mark this PR "
        f"ready for review and merge it to record the decision."
    )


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
    # Panel F8, CN-5: the identity the prompt STAMPS is the identity the memo
    # must carry back, checked field-for-field — read from the same pack the
    # prompt is built from, never re-derived from anywhere else.
    identity = verdict_identity_from_pack(pack)
    prompt = build_prompt(pack)

    resp = call(prompt)
    text = resp.content[0].text
    model_id = resp.model
    violations = lint_memo(text, verdict_outcome=outcome, expected_identity=identity)
    if not violations:
        return text, model_id

    retry_prompt = _append_violations(prompt, violations)
    resp2 = call(retry_prompt)
    text2 = resp2.content[0].text
    model_id2 = resp2.model
    violations2 = lint_memo(text2, verdict_outcome=outcome, expected_identity=identity)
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


def open_adjudication_pr(
    memo_text: str,
    *,
    identity: Identity,
    campaign: str,
    outcome: str,
    run_git: RunProc,
) -> str:
    """Open the draft PR touching ``docs/adjudications/<campaign>/
    <verdict-id>.md`` and nothing else (design §3.3), returning its URL.

    This function OWNS the file write — :func:`draft_memo` (Task 7) only
    returns memo text, never touches disk. Sequence, all mutation via the
    injected ``run_git`` (never a bare ``subprocess`` import — see
    :data:`RunProc`):

    1. **Crash recovery FIRST** (:func:`_existing_pr_url`): ``gh pr list
       --head adjudication/<campaign>/<slug> --state open`` — a prior,
       interrupted attempt that already reached ``gh pr create`` is ADOPTED
       here, creating nothing further (no worktree, no file write, no
       second PR). ``slug`` is :func:`_identity_slug` — deterministic, so a
       retried tick always re-derives the SAME branch name a prior attempt
       used.
    2. Otherwise: a THROWAWAY ``git worktree`` off the current HEAD (never
       the live checkout's own branch/working tree — mirrors
       :mod:`sibyl.optim.pr_writer`'s rationale: a daemon checkout on gmk is
       ``git pull``ed on a cron/post-merge hook, and must never be found
       mid-tick sitting on a feature branch or with staged changes).
    3. ``memo_text`` is written verbatim to the worktree's copy of the
       target path — byte-identical, no reformatting.
    4. ``git add <path>`` — this ONE path, never a directory or ``-A`` (a
       second staged path would silently widen the PR past
       ``docs/adjudications/<campaign>/<id>.md``, the authority boundary's
       one exception — design §3.6/global constraints).
    5. ``git commit`` + ``git push -u origin <branch>``.
    6. ``gh pr create --draft`` — ``--draft`` always present, ``--ready``
       never passed anywhere in this module (the authority boundary: only
       the OPERATOR marks a PR ready). ``--body`` is
       :func:`_pr_body` — a short summary + the memo path + a page hint,
       NEVER ``memo_text`` itself (the body is not T9's parse source, and
       GitHub caps bodies at 64KB well under a six-section memo).

    The throwaway worktree is removed in a ``finally`` (:func:`_remove_worktree`)
    on every path, including a raised failure partway through.

    **Narrow retry race:** a crash between a successful ``git push`` (step 5)
    and ``gh pr create`` (step 6) leaves a pushed-but-PR-less branch on the
    remote. A retried tick re-derives the SAME deterministic branch name,
    finds no PR to adopt (:func:`_existing_pr_url` empty), and re-attempts
    the whole sequence from a FRESH worktree/commit — its ``git push``
    (no ``--force``) then fails loudly with a non-fast-forward
    ``RuntimeError`` against the stray remote branch, rather than silently
    diverging or ever opening a duplicate PR. Recovery is manual: delete the
    stray remote branch (``git push origin --delete <branch>``) and let the
    next tick retry cleanly.
    """
    slug = _identity_slug(identity)
    branch = f"adjudication/{campaign}/{slug}"
    rel_path = f"{_ADJUDICATIONS_DIR}/{campaign}/{slug}.md"

    existing = _existing_pr_url(run_git, branch)
    if existing is not None:
        return existing

    tmp = tempfile.mkdtemp(prefix="shepherd-pr-")
    try:
        head = _run_ok(
            run_git,
            ["git", "rev-parse", "HEAD"],
            cwd=_REPO_ROOT,
            timeout_s=_GIT_SUBPROC_TIMEOUT_S,
        ).stdout.strip()
        # -B (force), deliberately deviating from pr_writer's "-b, never -B"
        # precedent: that rule guards against silently rewinding an
        # already-pushed PR's head, but `branch` is content-addressed
        # (deterministic `_identity_slug`) and `_existing_pr_url` above
        # already proved no open PR exists for it — so there is nothing
        # live to rewind, and -B lets a retried tick reuse a half-pushed
        # branch from a prior crashed attempt instead of failing outright.
        _run_ok(
            run_git,
            ["git", "worktree", "add", "-B", branch, tmp, head],
            cwd=_REPO_ROOT,
            timeout_s=_GIT_SUBPROC_TIMEOUT_S,
        )

        memo_path = Path(tmp) / rel_path
        memo_path.parent.mkdir(parents=True, exist_ok=True)
        memo_path.write_text(memo_text, encoding="utf-8")

        _run_ok(run_git, ["git", "add", rel_path], cwd=tmp, timeout_s=_GIT_SUBPROC_TIMEOUT_S)
        commit_msg = f"adjudication draft: {campaign} {outcome} ({slug})"
        _run_ok(
            run_git, ["git", "commit", "-m", commit_msg], cwd=tmp, timeout_s=_GIT_SUBPROC_TIMEOUT_S
        )
        _push_branch(run_git, branch, cwd=tmp)

        title = f"[draft] {campaign} adjudication — {outcome} ({slug})"
        body = _pr_body(campaign=campaign, outcome=outcome, memo_path=rel_path)
        create = _run_ok(
            run_git,
            ["gh", "pr", "create", "--draft", "--title", title, "--head", branch, "--body", body],
            cwd=tmp,
            timeout_s=_GH_SUBPROC_TIMEOUT_S,
        )
        pr_url = extract_pr_url(create.stdout)
        if pr_url is not None:
            return pr_url
        # A race: `gh pr create` reported success but printed no URL, or the
        # PR was created by a concurrent attempt between our check and our
        # create. Re-check rather than fabricate a URL or silently fail.
        adopted = _existing_pr_url(run_git, branch)
        if adopted is not None:
            return adopted
        raise RuntimeError(f"gh pr create did not emit a URL; stdout:\n{create.stdout}")
    finally:
        _remove_worktree(run_git, tmp)


#: `https://github.com/o/r/pull/1#issuecomment-123456789` -> `123456789`.
#: `gh pr view --json comments` reports each comment's GraphQL node id
#: (`IC_kwDO…`), which the REST comments endpoint does not accept — the
#: numeric id it DOES accept is only recoverable from the comment's own URL.
_ISSUECOMMENT_ID_RE = re.compile(r"#issuecomment-(\d+)$")


def _marker_comment_id(run_gh: RunProc, pr_url: str) -> str | None:
    """The numeric id of this PR's :data:`_COALESCE_MARKER` comment, or
    ``None`` when there is none yet (panel F8, CN-7 — see :func:`refresh_pr`).

    Reads ``gh pr view <pr_url> --json comments``, whose payload is an OBJECT
    (``{"comments": [...]}``), not the bare array ``gh pr list`` returns.
    Takes the LAST marker comment if somehow more than one exists: it is the
    freshest, and picking the newest is the same direction the fold-latest
    ledgers take. Never raises on a shape it does not recognise — an
    unparseable payload returns ``None``, which degrades to CREATING a marker
    comment (a duplicate notice at worst), never to overwriting a comment
    this function could not positively identify as ours.
    """
    proc = _run_ok(
        run_gh,
        ["gh", "pr", "view", pr_url, "--json", "comments"],
        cwd=_REPO_ROOT,
        timeout_s=_GH_SUBPROC_TIMEOUT_S,
    )
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    found: str | None = None
    for comment in payload.get("comments") or []:
        if not isinstance(comment, dict):
            continue
        if _COALESCE_MARKER not in str(comment.get("body") or ""):
            continue
        m = _ISSUECOMMENT_ID_RE.search(str(comment.get("url") or ""))
        if m is not None:
            found = m.group(1)
    return found


def refresh_pr(job: ShepherdJob, verdict: Verdict, *, run_gh: RunProc) -> None:
    """Per-``(campaign, outcome)`` coalescing (design §3.1): while a job for
    that pair is OPEN, a new eligible verdict of the same pair updates the
    existing PR instead of opening a second one — by upserting ONE marker
    comment (:data:`_COALESCE_MARKER` + the new verdict's identity fields)
    rather than touching the memo file or the PR itself.

    **Upserts by MARKER, not by author (panel F8, CN-7).** This used to be a
    single ``gh pr comment <pr_url> --edit-last --create-if-none`` call,
    justified by "this module is the only thing that ever posts a PR comment".
    ``gh pr comment --help`` settles the operative scope: *"--edit-last: Edit
    the last comment of **the current user**"* — the ACCOUNT, not the module.
    The shepherd authenticates with the token in ``/etc/sibyl/env``, which on
    gmk is the operator's own GitHub identity, so an operator comment on the
    draft PR ("holding this until Friday") IS the current user's last comment
    and the next coalesced verdict silently rewrote it into the coalesce
    notice — destruction of operator input, with no error. So: list the PR's
    comments, find the one carrying :data:`_COALESCE_MARKER`, and PATCH that
    comment by id; create a new comment only when no marker comment exists.
    Still never a second marker comment, never a page — a coalesced verdict is
    explicitly NOT a new adjudication event.
    """
    new_identity = ack_key(verdict)
    body = (
        f"{_COALESCE_MARKER}\n"
        f"Another {job.campaign} {job.outcome} verdict landed for this open "
        f"question:\n"
        f"- run: {new_identity[0]}\n"
        f"- attempt: {new_identity[1]}\n"
        f"- kind: {new_identity[2]}\n"
        f"- content_sha256: {new_identity[3]}\n"
    )
    comment_id = _marker_comment_id(run_gh, job.pr_url)
    if comment_id is None:
        _run_ok(
            run_gh,
            ["gh", "pr", "comment", job.pr_url, "--body", body],
            cwd=_REPO_ROOT,
            timeout_s=_GH_SUBPROC_TIMEOUT_S,
        )
        return
    _run_ok(
        run_gh,
        [
            "gh",
            "api",
            "--method",
            "PATCH",
            f"repos/{_REPO_SLUG}/issues/comments/{comment_id}",
            "-f",
            f"body={body}",
        ],
        cwd=_REPO_ROOT,
        timeout_s=_GH_SUBPROC_TIMEOUT_S,
    )


def page(
    job: ShepherdJob,
    verdict: Verdict,
    *,
    transport: TelegramTransport | None = None,
) -> bool:
    """One informational Telegram page (design §3.4) via
    :class:`~sibyl.monitoring.verdict_transport.TelegramTransport` —
    ``transport=None`` (the production default) constructs a real one.
    ``TelegramTransport.send`` always calls the underlying primitive with
    ``parse_mode=None`` (bare ``send_telegram_text`` defaults Markdown ON
    and REJECTS underscore-bearing headlines like
    ``terminal_non_powerable`` — this function relies on that transport
    invariant rather than re-implementing it).

    Returns the confirmed-send bool. This function does NOT touch the
    store: incrementing the page counter (``store.append_page``) is the
    CALLER's job, and must happen ONLY when this returns ``True`` — a
    failed send must leave the job exactly as pageable as it was before.
    """
    if transport is None:
        transport = TelegramTransport()
    headline = f"{job.campaign} {job.outcome} — {_one_line(verdict.headline)}"
    body = (
        f"PR: {_one_line(job.pr_url)}\n"
        f"Adjudication needed — fill the decision block in the memo file "
        f"linked from that PR, then merge to close this loop."
    )
    return bool(transport.send(headline, body))


def maybe_repage(
    job: ShepherdJob,
    *,
    now: float,
    transport: TelegramTransport | None = None,
) -> bool:
    """Truth table (task-8 brief, tested verbatim):

    * ``paged_at`` set, ``repaged_at`` ``None``, ``now - paged_at > 24h`` ->
      repage.
    * ``paged_at`` ``None``, ``now - created_at > 24h`` -> the INITIAL page
      is still due (a failed first send must not strand the verdict
      forever) — this counts as ``kind="initial"`` when the caller stamps
      the store, not ``"repage"``.
    * Anything else (already repaged once, or neither threshold crossed) ->
      ``False``, nothing sent.

    Like :func:`page`, this function never touches the store — it only
    sends and reports whether the send was confirmed. The caller determines
    which ``kind`` to stamp via ``store.append_page`` by re-inspecting the
    SAME (immutable) ``job`` it passed in: ``job.paged_at is None`` means
    the send just made was the initial one; otherwise it was a repage. The
    store's own ``append_page`` still enforces the durable ≤2-page cap
    regardless of what this function decides.
    """
    if job.status != "open":
        return False
    if transport is None:
        transport = TelegramTransport()

    if job.paged_at is None:
        if now - job.created_at <= _PAGE_DUE_AFTER_S:
            return False
        headline = f"{job.campaign} {job.outcome} — adjudication needed"
        body = f"PR: {job.pr_url}\n(initial page — the first send attempt did not land)"
        return bool(transport.send(headline, body))

    if job.repaged_at is not None:
        return False
    if now - job.paged_at <= _PAGE_DUE_AFTER_S:
        return False
    headline = f"{job.campaign} {job.outcome} — still awaiting adjudication"
    body = f"PR: {job.pr_url}\n(24h reminder — still open, no decision recorded yet)"
    return bool(transport.send(headline, body))


#: `list_prs`/`read_merged_memo`'s pinned shapes (task-9 brief) — kept as
#: named aliases so `poll_merged_adjudications`'s own signature stays
#: readable and so `make_real_list_prs`/`make_real_read_merged_memo` below
#: type-check against exactly what callers (Task 10a's `tick`) must supply.
ListPrs = Callable[[str], list[dict[str, Any]]]
ReadMergedMemo = Callable[[str, str, str], str]


def _memo_paths(pr: dict[str, Any]) -> list[str]:
    """Every file this PR touches under `docs/adjudications/` — `gh pr
    list` has no path filter of its own (task-9 brief), so this is the
    client-side filter every caller below applies before doing anything
    else with a PR row."""
    files = pr.get("files") or []
    return [
        str(f["path"]) for f in files if str(f.get("path", "")).startswith(_ADJUDICATIONS_PREFIX)
    ]


def _only_memo_path(pr: dict[str, Any]) -> str:
    """The ONE memo path this PR is allowed to touch. Two (or zero, which
    should be unreachable given callers only ever pass PRs `_memo_paths`
    already proved non-empty) is refused loudly — never a guess at which
    file is "the real one" (task-9 brief: "two memo files in one PR →
    refused loudly"; the same never-guess posture `shepherd_memo`'s fence-
    collision guard takes, Ruling 10)."""
    paths = _memo_paths(pr)
    if len(paths) != 1:
        raise RuntimeError(
            f"PR {pr.get('url')!r} touches {len(paths)} file(s) under "
            f"{_ADJUDICATIONS_PREFIX!r}, expected exactly one: {paths}"
        )
    return paths[0]


def _owned_memo_path(store: ShepherdStore, pr: dict[str, Any]) -> str:
    """:func:`_only_memo_path`, gated on OWNERSHIP first.

    The exactly-one refusal exists for PRs the shepherd drafted: their memo
    path is the identity carrier, so a second memo file means never guess.
    Applied before the has-a-job check it also caught PRs the shepherd never
    drafted — on gmk from 2026-09-02 12:00 EDT, #2094 (a human's VS-10 trial
    record: a README plus four JSON artifacts under
    ``docs/adjudications/vs10/``) raised here on every 15-minute tick, which
    :func:`_poll_merged` folded into ``errors`` → exit 1 → one OnFailure page
    per tick, 472 times, while the shepherd itself had nothing to adjudicate.
    A multi-file PR with NO job for its URL is a foreign artifact bundle, and
    foreign PRs under the prefix are skipped, never counted as breakage (panel
    F8, CN-2). The same holds for a jobless PR whose ONE file under the prefix
    is not a memo at all — a non-``.md`` artifact, or a path that is not
    ``docs/adjudications/<campaign>/<id>.md`` (a README at the prefix root):
    the 2026-09-07 panel's "same outage, different trigger". A multi-file PR
    WITH a job is still refused loudly — until every identity it carried has a
    terminal adjudication on the ledger (the operator answered the question in
    a follow-up PR, which is the printed remedy), after which the broken draft
    is superseded and stops paging; a refusal nobody can acknowledge is not a
    signal. "Answered" is deliberately timeless and campaign-agnostic: an
    identity is a content-addressed verdict artifact ``(run, attempt, kind,
    sha256)`` with ONE answer under first-wins, so a draft for an identity the
    ledger already holds a terminal decision for is a duplicate by definition —
    there is no epoch in which quieting it hides a live question (round-2 panel
    asked for epoch scoping; this is why it is not needed).

    "Ownership" means a CURRENT folded job names this URL. ``jobs_for_pr``
    reads strict, so a corrupt store raises here (→ ``errors`` → exit 1),
    never returns a false empty; closed jobs persist in the fold, so a
    reopened PR keeps its ownership. The one accepted gap: an identity
    withdrawn and re-staged to a NEW PR leaves the old draft looking foreign
    — if that old PR is later merged with a second file it is skipped, not
    refused. Contrived, and documented rather than solved (panel 2026-09-07)."""
    paths = _memo_paths(pr)
    pr_url = str(pr.get("url") or "")
    jobs = store.jobs_for_pr(pr_url)

    def _foreign(what: str) -> _SkipPr:
        return _SkipPr(f"PR {pr_url!r} {what} and has no matching shepherd job — foreign, skipped")

    if len(paths) > 1:
        if not jobs:
            raise _foreign(
                f"touches {len(paths)} file(s) under {_ADJUDICATIONS_PREFIX!r} "
                f"(an artifact bundle, not a memo): {paths}"
            )
        answered = store.adjudicated_identities()
        if all(j.identity in answered for j in jobs):
            raise _SkipPr(
                f"PR {pr_url!r} touches {len(paths)} file(s) under "
                f"{_ADJUDICATIONS_PREFIX!r} but every identity it carried is already "
                "adjudicated elsewhere — superseded draft, skipped"
            )
    path = _only_memo_path(pr)  # zero files, or owned + several: loud
    if not jobs:
        if not path.endswith(".md"):
            raise _foreign(f"'s only file under the prefix is not a memo ({path!r})")
        try:
            _campaign_from_memo_path(path)
        except RuntimeError as exc:
            raise _foreign(f"'s only file under the prefix is not a memo path ({exc})") from exc
    return path


def _campaign_from_memo_path(path: str) -> str:
    """`docs/adjudications/<campaign>/<slug>.md` -> `<campaign>` — the
    single source of truth for a polled PR's campaign (rather than trusting
    a job lookup, which a malformed block or a job the store lost track of
    could leave unavailable)."""
    parts = path.split("/")
    if len(parts) != 4 or parts[0] != "docs" or parts[1] != "adjudications" or not parts[3]:
        raise RuntimeError(
            f"memo path {path!r} does not match docs/adjudications/<campaign>/<id>.md"
        )
    return parts[2]


def _parse_decided_at(raw: str) -> float:
    """The operator's raw `decided_at` text (or a PR's `closedAt`, same
    ISO-8601 shape) -> epoch seconds. `datetime.fromisoformat` (Python
    3.11+) accepts a trailing ``Z`` directly, matching both the golden-memo
    fixture format (``"2026-09-01T10:00:00Z"``) and real `gh` `closedAt`
    output. A naive (no-tzinfo) timestamp is assumed UTC rather than the
    host's local zone, so this function's result never depends on where it
    runs. Raises `ValueError` on unparseable text — callers decide what
    that means for THEIR row (a merged PR's `decided_at` degrades the whole
    row to `parse_error`; `closedAt` is GitHub's own field and is never
    expected to fail this)."""
    text = raw.strip()
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _already_recorded(store: ShepherdStore, identity: Identity, merge_commit_sha: str) -> bool:
    """Whether `store.append_adjudication` would treat `(identity,
    merge_commit_sha)` as a duplicate. Checked BEFORE the store write and
    before any PAGING for a PR — but NOT before job closure. A crash
    between `store.append_adjudication` and the matching `_close_jobs_for_
    pr`/`_close_job` call in an earlier poll can leave the row recorded
    but the job(s) still "open"; every call site re-closes (idempotent —
    `_close_job` skips a job already at `status`) before its `continue` so
    that window can't wedge a job open forever. Never re-append a row and
    never re-page on this path — the ledger and the operator were already
    told once; only the closure was missed."""
    return any(
        (a.identity, a.merge_commit_sha) == (identity, merge_commit_sha)
        for a in store.adjudications()
    )


def _close_job(store: ShepherdStore, job: ShepherdJob, *, status: str) -> None:
    """Append a fresh closing row for ONE job. A job already at `status` is
    skipped rather than re-appended — harmless either way (folding keeps
    the same result), but avoids padding the ledger with no-op rows on a
    duplicate poll that still reached this far for some OTHER identity's
    row.

    **`done` never regresses to `withdrawn` (panel F8, CN-1 defence).** A job
    reaches `"done"` only because a PR carrying it MERGED; nothing that
    happens afterwards can make that PR unmerged, so a later `"withdrawn"`
    close is always a bug upstream — and folding it in would rewrite the
    job's story into a factual lie on an append-only ledger. Refused here
    rather than trusted, because this is the exact shape CN-1's missing merge
    guard produced (a merged PR handed to the withdrawn pass). Logged, never
    raised: the caller's own row is the load-bearing write, and a wedge is
    not an improvement over a stale status.
    """
    if job.status == "done" and status == "withdrawn":
        logger.error(
            "refusing to regress job %r from 'done' to 'withdrawn' (PR %s); "
            "a merged PR cannot become unmerged",
            job.identity,
            job.pr_url,
        )
        return
    if job.status == status:
        return
    store.append_job(
        ShepherdJob(
            identity=job.identity,
            campaign=job.campaign,
            outcome=job.outcome,
            pr_url=job.pr_url,
            created_at=job.created_at,
            paged_at=job.paged_at,
            repaged_at=job.repaged_at,
            status=status,
        )
    )


def _close_jobs_for_pr(store: ShepherdStore, *, pr_url: str, status: str) -> None:
    """F7 #4: every job this PR was ever opened OR coalesced onto (there
    can be more than one identity per `pr_url` — see `refresh_pr`'s
    coalescing) gets a fresh closing row, all at the SAME `status`. Used
    where every job tied to a PR always closes the same way (a merged PR,
    valid or malformed, always closes ALL its jobs `"done"`) — `_poll_
    withdrawn` closes jobs individually instead (`_close_job`), because a
    withdrawn PR can carry a MIX of genuine withdrawals and Ruling-14
    conflict-skips that must close to different statuses."""
    for job in store.jobs_for_pr(pr_url):
        _close_job(store, job, status=status)


def _primary_job_for_pr(store: ShepherdStore, pr_url: str) -> ShepherdJob | None:
    """The deterministic job to recover an identity/campaign/outcome from
    when the text itself can't be trusted (malformed block) or is silent
    (a Ruling-14 conflict skip) — sorted by identity so a PR with more than
    one coalesced job (`refresh_pr`) always picks the same one."""
    jobs = sorted(store.jobs_for_pr(pr_url), key=lambda j: j.identity)
    return jobs[0] if jobs else None


def _page_best_effort(
    store: ShepherdStore,
    *,
    job: ShepherdJob,
    headline: str,
    body: str,
    transport: TelegramTransport,
) -> bool:
    """Shared kind-selection + cap-respecting send for the two "something
    needs the operator's attention but there's no fresh `Verdict` to build
    a normal `page()` call from" cases (`_page_parse_error`,
    `_page_conflicting_adjudication`) — both fire at merge/poll time, not
    draft time. `kind` is derived the same way `maybe_repage`'s caller
    infers it from the SAME job object (task-8 report): `job.paged_at is
    None` means the send about to happen is this identity's initial page;
    otherwise it's a repage. If BOTH slots are already spent, this is a
    silent no-op by design — the caller's own row (the thing that actually
    matters for data integrity) is written or skipped before this ever
    runs, and the store's ≤2 cap is a deliberate ceiling, not a bug to
    route around by raising here.

    Returns whether a page was actually CONFIRMED — `False` for both the
    cap-exhausted no-op and a transport that refused. Ruling 18: a confirmed
    page here is a DETECTION under the exit contract, so it has to be
    reportable all the way back up to `TickStats`; the earlier `-> None`
    made a real Telegram send invisible to the tick that caused it.
    """
    kind: Literal["initial", "repage"] | None
    if job.paged_at is None:
        kind = "initial"
    elif job.repaged_at is None:
        kind = "repage"
    else:
        kind = None
    if kind is None:
        return False
    if not bool(transport.send(headline, body)):
        return False
    store.append_page(job.identity, at=time.time(), kind=kind)
    return True


def _page_parse_error(
    store: ShepherdStore,
    *,
    job: ShepherdJob,
    pr_url: str,
    reason: str,
    transport: TelegramTransport,
) -> None:
    """ "malformed -> ... AND one page via store.append_page (same ≤2 cap)"
    (task-9 brief). Mirrors `page`'s `parse_mode=None` Telegram send, but
    can't call `page()` itself — that function needs a fresh `Verdict` for
    its headline, and there is none here. The parse-error ADJUDICATION row
    is written by the caller regardless of whether this page actually
    sends (see `_page_best_effort`) — never silent even when the cap is
    already spent.
    """
    headline = f"{job.campaign} {job.outcome} — adjudication PR merged but could not be parsed"
    body = (
        f"PR: {_one_line(pr_url)}\n"
        f"Parse error: {_one_line(reason)}\n"
        f"The decision block in the merged memo file could not be read. Fix it "
        f"in a follow-up PR touching that ONE file and nothing else under "
        f"docs/adjudications/ — a multi-file bundle is skipped as foreign."
    )
    _page_best_effort(store, job=job, headline=headline, body=body, transport=transport)


def _page_conflicting_adjudication(
    store: ShepherdStore, *, job: ShepherdJob, pr_url: str, transport: TelegramTransport
) -> bool:
    """Ruling 14 (task-9 fix round 1): a SECOND PR merged or closed an
    "answer" for an identity that already carries a TERMINAL adjudication
    from elsewhere. Reachable path: a `parse_error` re-enters eligibility
    (`parse_error` is deliberately excluded from `EXCLUDING_DECISIONS`) —
    the operator's manual fix-PR (the parse-error page's own suggested
    remedy) merges an answer, AND a separately auto-drafted retry PR for
    the SAME identity also later merges. First-wins: the ledger keeps the
    FIRST terminal decision and never lets fold-latest-wins silently
    reverse it; this second one is dropped (see the call sites in
    `_poll_merged`/`_poll_withdrawn`), and this page is the only trace that
    a conflict happened at all.

    Returns whether that page was CONFIRMED (Ruling 18) so the tick can fold
    it into `TickStats.pages`. It is no longer the only trace: panel F8's
    CN-3 pairs every conflict skip with a durable non-terminal
    `conflict_ignored` row (`_record_conflict_ignored`), written BEFORE this
    send, so a Telegram outage can no longer erase the fact that a second
    answer was dropped.
    """
    headline = f"{job.campaign} {job.outcome} — conflicting adjudication ignored"
    body = (
        f"PR: {_one_line(pr_url)}\n"
        f"This identity already has a terminal adjudication on record. The "
        f"ledger keeps the FIRST decision — this conflicting one was ignored."
    )
    return _page_best_effort(store, job=job, headline=headline, body=body, transport=transport)


@dataclass(frozen=True)
class PollOutcome:
    """What one :func:`poll_merged_adjudications` pass produced.

    Replaces the F7-pinned bare ``list[Adjudication]`` return (Ruling 18).
    That list could only describe writes, and a Ruling-14 **conflict skip
    deliberately writes no row** — so a real "conflicting adjudication
    ignored" Telegram page went out while the tick reported
    ``TickStats(0, …)``/``detected=False``, contradicting the exit
    contract's "a confirmed page" clause. The conflict guard postdates the
    F7 pin, and the exit truth table is the higher authority, so the return
    type yields. (A conflict skip now DOES write a row — a non-terminal
    ``conflict_ignored`` one, panel F8 CN-3 — but ``conflict_pages`` stays,
    because the page and the row are separately observable and only the page
    is a delivery.)

    ``conflict_pages`` counts CONFIRMED sends only — a cap-exhausted no-op
    or a refused transport contributes nothing, exactly like every other
    page counter in this module.

    ``errors``/``skipped`` are the panel-F8 CN-2 per-PR containment counters,
    deliberately SEPARATE:

    * ``errors`` — a PR whose processing raised. Logged at ERROR and folded
      into :attr:`TickStats.errors`, so the tick exits `1` and the unit's
      ``OnFailure`` alarm fires. A malformed memo PATH (``docs/adjudications/
      README.md``, a batch PR touching two memo files) lands here.
    * ``skipped`` — a PR under ``docs/adjudications/`` with NO matching
      shepherd job. NOT an error: the parse-error page's own body invites the
      operator to "fix it in a follow-up PR touching the same file", and that
      human PR has no job by construction. Counting it as an error would exit
      `1` on every tick for as long as the PR stays inside the ``--limit 100``
      window — punishing the operator for following the printed remedy.
    """

    rows: list[Adjudication]
    conflict_pages: int
    errors: int = 0
    skipped: int = 0


class _SkipPr(Exception):
    """This PR has no matching shepherd job, so there is nothing to
    adjudicate, withdraw, or page through (panel F8, CN-2). Benign by
    construction — raised where the code previously raised ``RuntimeError``
    and wedged the entire poll, every tick, for both passes."""


def _record_conflict_ignored(
    store: ShepherdStore,
    *,
    job: ShepherdJob,
    campaign: str,
    pr_url: str,
    dedup_key: str,
    decided_at: float,
    transport: TelegramTransport,
) -> tuple[Adjudication, int]:
    """Ruling 14's conflict skip, made durable (panel F8, CN-3).

    The skip used to be deduped on ``primary.status != "open"``, justified as
    "an EARLIER poll already closed it and paged once". That conflates
    *already paged* with *closed by some other path*, and three reachable
    states make the difference load-bearing: CN-1's false ``withdrawn`` closing
    the job first; a reopen-then-merge of an accidentally-closed PR; and a
    ``_page_conflicting_adjudication`` that returned ``False`` (Telegram down)
    after the jobs were already closed — in which case the page was the ONLY
    carrier and the conflict became unreportable forever. In all three, a REAL
    merged operator decision hit the conflict branch and was ``continue``d with
    no row, no page and no trace.

    A non-terminal ``conflict_ignored`` row fixes all three at once: it gives
    the skip the same durable ``(identity, merge_commit_sha)`` dedup key every
    other branch uses (so repeat polls are caught by ``_already_recorded``
    rather than by job status), and it survives a failed send. It is absent
    from ``EXCLUDING_DECISIONS``, so it never closes an identity's loop and
    never competes with the FIRST terminal decision the ledger keeps.
    """
    row = Adjudication(
        identity=job.identity,
        campaign=campaign,
        decided_at=decided_at,
        decision=CONFLICT_IGNORED,
        chosen_option=None,
        pr_url=pr_url,
        merge_commit_sha=dedup_key,
        operator_note=(
            "A terminal adjudication for this identity already exists on another "
            "PR; this second answer was ignored (first-wins)."
        ),
    )
    store.append_adjudication(row)
    paged = _page_conflicting_adjudication(store, job=job, pr_url=pr_url, transport=transport)
    return row, int(paged)


def _poll_one_merged(
    store: ShepherdStore,
    *,
    pr: dict[str, Any],
    read_merged_memo: ReadMergedMemo,
    transport: TelegramTransport,
) -> tuple[list[Adjudication], int]:
    """One merged PR's whole story — split out of :func:`_poll_merged` so the
    loop body can be wrapped in ONE ``try`` (panel F8, CN-2) without burying
    the branch logic inside it. Returns ``(rows appended, confirmed conflict
    pages)``; raises :class:`_SkipPr` when the PR has no shepherd job to
    recover an identity from."""
    path = _owned_memo_path(store, pr)
    campaign = _campaign_from_memo_path(path)
    pr_url = str(pr["url"])
    merge = pr.get("mergeCommit") or {}
    sha = str(merge.get("oid") or "")
    if not sha:
        raise RuntimeError(f"merged PR {pr_url!r} has no mergeCommit.oid")

    # F7 Critical #1: the FILE at the merge SHA is the ONLY parse
    # source — the PR body mirror is empty by construction (lint
    # enforces it) and is NEVER read here.
    text = read_merged_memo(_REPO_SLUG, path, sha)
    parsed: DecisionBlock | ParseError = parse_decision_block(text)

    decided_at: float | None = None
    if isinstance(parsed, DecisionBlock):
        try:
            decided_at = _parse_decided_at(parsed.decided_at)
        except ValueError:
            parsed = ParseError(
                f"decided_at {parsed.decided_at!r} could not be parsed as a timestamp"
            )

    if isinstance(parsed, DecisionBlock):
        # Panel F8, CN-4: the block's identity must be one this PR's OWN jobs
        # carry. The malformed branch below is already careful to recover
        # identity from the job precisely because memo TEXT can't be trusted;
        # the valid branch extended that trust with no check at all, so an
        # operator adjudicating two draft PRs in one sitting and pasting B's
        # block into A's memo recorded a TERMINAL decision for B with A's
        # PR/sha as provenance — permanent, on an append-only ledger — and
        # closed A "done" with no row of its own. Sourcing identity FROM THE
        # BLOCK (design line: never from a job lookup) is about where the
        # value comes from; a membership check is compatible with that.
        #
        # Scoped to PRs that HAVE jobs: a PR with none is the operator's own
        # follow-up fix-PR (the parse-error page's printed remedy), whose
        # self-contained block is the only identity there is — the design's
        # "the memo file is a complete record with no side channel" property.
        pr_identities = {j.identity for j in store.jobs_for_pr(pr_url)}
        if pr_identities and parsed.identity not in pr_identities:
            parsed = ParseError(
                f"decision block identity {parsed.identity!r} is not one this PR's "
                f"shepherd job(s) carry ({sorted(pr_identities)!r}) — the block "
                "belongs to a different question"
            )

    if isinstance(parsed, DecisionBlock):
        assert decided_at is not None
        identity = parsed.identity
        if _already_recorded(store, identity, sha):
            # The adjudication row is already on the ledger, but a
            # crash between `store.append_adjudication` and this same
            # `_close_jobs_for_pr` call in an EARLIER poll can leave
            # the job(s) still "open" — closure is the only thing this
            # branch still owes. Idempotent either way (`_close_job`
            # skips a job already at `status`), and deliberately no
            # new adjudication row / no page: the ledger and the
            # operator were already told about this PR once.
            _close_jobs_for_pr(store, pr_url=pr_url, status="done")
            return [], 0
        if identity in store.adjudicated_identities():
            # Ruling 14 (task-9 fix round 1): a SECOND PR merging an
            # answer for an identity that already has a terminal
            # decision elsewhere. `_already_recorded` above already
            # ruled out "same (identity, merge_commit_sha)" — reaching
            # here means a DIFFERENT merge sha answers the same
            # question. First-wins: no second TERMINAL row, jobs still
            # close (their story is over either way), operator paged,
            # and a durable non-terminal `conflict_ignored` row records
            # that this happened (CN-3).
            primary = _primary_job_for_pr(store, pr_url)
            if primary is None:
                raise _SkipPr(
                    f"merged PR {pr_url!r} answers already-adjudicated identity "
                    f"{identity!r} and has no matching shepherd job"
                )
            _close_jobs_for_pr(store, pr_url=pr_url, status="done")
            row, paged = _record_conflict_ignored(
                store,
                job=primary,
                campaign=campaign,
                pr_url=pr_url,
                dedup_key=sha,
                decided_at=decided_at,
                transport=transport,
            )
            return [row], paged
        row = Adjudication(
            identity=identity,
            campaign=campaign,
            decided_at=decided_at,
            decision=parsed.decision,
            chosen_option=parsed.chosen_option,
            pr_url=pr_url,
            merge_commit_sha=sha,
            operator_note=parsed.operator_note,
        )
        store.append_adjudication(row)
        _close_jobs_for_pr(store, pr_url=pr_url, status="done")
        return [row], 0

    # Malformed: identity can't be trusted from the text (that's what
    # "malformed" means here), so it comes from the job(s) this PR was
    # opened/coalesced for instead (deterministic pick among coalesced
    # identities sharing one `pr_url`).
    primary = _primary_job_for_pr(store, pr_url)
    if primary is None:
        raise _SkipPr(
            f"merged PR {pr_url!r} under {path!r} has a malformed decision block "
            f"({parsed.reason}) and no matching shepherd job to recover an identity from"
        )
    identity = primary.identity
    if _already_recorded(store, identity, sha):
        # Same crash-window wedge as the valid-block branch above: the
        # row is already recorded but an earlier poll may have died
        # before closing the job(s). Close (idempotent) and stop —
        # no new row, no re-page.
        _close_jobs_for_pr(store, pr_url=pr_url, status="done")
        return [], 0
    if identity in store.adjudicated_identities():
        # Panel F8, CN-27: the parse-error branch was the only one missing
        # the first-wins guard, and because `parse_error` is absent from
        # `EXCLUDING_DECISIONS` the store's own belt does not refuse it
        # either — so an already-terminal identity could still collect an
        # extra parse_error row plus a page. Treated as the conflict it is.
        _close_jobs_for_pr(store, pr_url=pr_url, status="done")
        row, paged = _record_conflict_ignored(
            store,
            job=primary,
            campaign=campaign,
            pr_url=pr_url,
            dedup_key=sha,
            decided_at=time.time(),
            transport=transport,
        )
        return [row], paged
    closed_raw = str(pr.get("closedAt") or "")
    row_decided_at = _parse_decided_at(closed_raw) if closed_raw else time.time()
    row = Adjudication(
        identity=identity,
        campaign=campaign,
        decided_at=row_decided_at,
        decision="parse_error",
        chosen_option=None,
        pr_url=pr_url,
        merge_commit_sha=sha,
        operator_note=parsed.reason,
    )
    store.append_adjudication(row)
    # Close BEFORE paging: `append_page` (inside `_page_parse_error`)
    # re-appends a job snapshot copying `current.status` off the
    # freshest fold — closing first means that fold already sees
    # "done", so the page's own re-append can never resurrect "open".
    _close_jobs_for_pr(store, pr_url=pr_url, status="done")
    _page_parse_error(store, job=primary, pr_url=pr_url, reason=parsed.reason, transport=transport)
    return [row], 0


def _poll_merged(
    store: ShepherdStore,
    *,
    list_prs: ListPrs,
    read_merged_memo: ReadMergedMemo,
    transport: TelegramTransport,
) -> PollOutcome:
    out: list[Adjudication] = []
    conflict_pages = errors = skipped = 0
    for pr in list_prs("merged"):
        if not _memo_paths(pr):
            continue
        # Panel F8, CN-2: ONE non-conforming PR used to raise straight out of
        # this loop and take the whole poll with it — including the withdrawn
        # pass, which never ran at all. Per-PR containment: every other PR in
        # the window is still processed.
        try:
            rows, paged = _poll_one_merged(
                store, pr=pr, read_merged_memo=read_merged_memo, transport=transport
            )
        except _SkipPr as skip:
            logger.warning("shepherd poll skipping merged PR: %s", skip)
            skipped += 1
            continue
        except Exception:
            logger.exception(
                "shepherd poll failed on merged PR %r; the rest of the poll still runs",
                pr.get("url"),
            )
            errors += 1
            continue
        out.extend(rows)
        conflict_pages += paged
    return PollOutcome(rows=out, conflict_pages=conflict_pages, errors=errors, skipped=skipped)


def _poll_one_withdrawn(
    store: ShepherdStore, *, pr: dict[str, Any], transport: TelegramTransport
) -> tuple[list[Adjudication], int]:
    """One closed-WITHOUT-merging PR's story (see :func:`_poll_one_merged` for
    why the loop body is a function). Raises :class:`_SkipPr` when the PR has
    no shepherd job — which, for a foreign PR under ``docs/adjudications/``,
    is the normal case."""
    path = _owned_memo_path(store, pr)
    campaign = _campaign_from_memo_path(path)
    pr_url = str(pr["url"])
    jobs = sorted(store.jobs_for_pr(pr_url), key=lambda j: j.identity)
    if not jobs:
        raise _SkipPr(
            f"closed PR {pr_url!r} under {path!r} has no matching shepherd job to withdraw"
        )
    closed_raw = str(pr.get("closedAt") or "")
    decided_at = _parse_decided_at(closed_raw) if closed_raw else time.time()

    out: list[Adjudication] = []
    conflict_pages = 0
    # Closed per-job, not per-PR (unlike `_poll_merged`'s uniform
    # `_close_jobs_for_pr`): a withdrawn PR can carry a MIX of genuine
    # withdrawals ("withdrawn") and Ruling-14 conflict-skips ("done"),
    # coalesced onto the same `pr_url` under different identities.
    for job in jobs:
        # `merge_commit_sha` has no real value here (nothing was ever
        # merged) — the PR's own URL stands in, giving `(identity,
        # merge_commit_sha)` a stable, PR-specific dedup key exactly
        # like the merged branches above use the real merge sha.
        if _already_recorded(store, job.identity, pr_url):
            # Same crash-window wedge as `_poll_merged`: the row is
            # already recorded but an earlier poll may have died
            # before closing this job. Close (idempotent) and stop —
            # no new row, no re-page. `_close_job` refuses a
            # `done -> withdrawn` regression, so a job this PR's
            # conflict branch already closed "done" stays "done".
            _close_job(store, job, status="withdrawn")
            continue
        if job.identity in store.adjudicated_identities():
            # Ruling 14: this identity's real decision already lives
            # on a different PR — a withdrawal can never supersede it.
            # CN-3: recorded as a durable `conflict_ignored` row rather
            # than deduped on job status, so a repeat poll is caught by
            # `_already_recorded` above and the event outlives a send
            # that failed.
            _close_job(store, job, status="done")
            row, paged = _record_conflict_ignored(
                store,
                job=job,
                campaign=campaign,
                pr_url=pr_url,
                dedup_key=pr_url,
                decided_at=decided_at,
                transport=transport,
            )
            out.append(row)
            conflict_pages += paged
            continue
        row = Adjudication(
            identity=job.identity,
            campaign=campaign,
            decided_at=decided_at,
            decision="withdrawn",
            chosen_option=None,
            pr_url=pr_url,
            merge_commit_sha=pr_url,
            operator_note="PR closed without merging.",
        )
        store.append_adjudication(row)
        out.append(row)
        _close_job(store, job, status="withdrawn")
    return out, conflict_pages


def _poll_withdrawn(
    store: ShepherdStore, *, list_prs: ListPrs, transport: TelegramTransport
) -> PollOutcome:
    out: list[Adjudication] = []
    conflict_pages = errors = skipped = 0
    for pr in list_prs("closed"):
        # ------------------------------------------------------------------
        # Panel F8, CN-1 (Critical). `gh pr list --state closed` INCLUDES
        # MERGED PRs — probed on the real binary against the real repo, where
        # 6/6 rows came back `state: MERGED`. GitHub's state model treats
        # "closed" as the superset; only `--state open` is disjoint from it.
        # So `poll_merged_adjudications` hands the SAME adjudication PR to
        # `_poll_merged` and then to this pass inside one call, and the two
        # dedup namespaces cannot see each other by construction (merged rows
        # key on the merge `oid`, withdrawn rows key on the `pr_url`), so
        # `_already_recorded` below is always False for a row the merged pass
        # just wrote. Two branches then fell through and appended
        # `decision="withdrawn", operator_note="PR closed without merging."`
        # for a PR that MERGED — a factual lie on an append-only ledger, and
        # a TERMINAL one, which permanently excluded the identity:
        #   * a `parse_error` PR (parse_error is deliberately NOT terminal, so
        #     the identity is not in `adjudicated_identities()`) — this killed
        #     the design's own documented remedy, "a corrected memo must be
        #     able to re-enter eligibility";
        #   * a COALESCED second identity, which never got a merged row of its
        #     own (only `parsed.identity` does).
        # The 251 green tests missed it because the poll double stored
        # `{"merged": merged, "closed": closed}` — disjoint by construction.
        # The fake did not model the API.
        # ------------------------------------------------------------------
        if pr.get("mergeCommit"):
            continue
        if not _memo_paths(pr):
            continue
        try:
            rows, paged = _poll_one_withdrawn(store, pr=pr, transport=transport)
        except _SkipPr as skip:
            logger.warning("shepherd poll skipping closed PR: %s", skip)
            skipped += 1
            continue
        except Exception:
            logger.exception(
                "shepherd poll failed on closed PR %r; the rest of the poll still runs",
                pr.get("url"),
            )
            errors += 1
            continue
        out.extend(rows)
        conflict_pages += paged
    return PollOutcome(rows=out, conflict_pages=conflict_pages, errors=errors, skipped=skipped)


def poll_merged_adjudications(
    store: ShepherdStore,
    *,
    list_prs: ListPrs,
    read_merged_memo: ReadMergedMemo,
    transport: TelegramTransport,
) -> PollOutcome:
    """Close the loop (design §3.5, F7 Critical #1): read the operator's
    decision back out of a merged adjudication PR and append it to
    :attr:`~sibyl.monitoring.shepherd_store.ShepherdStore.adjudications_path`.

    **The PR body is NEVER read.** T6 lints the draft's decision block
    empty, and the operator fills it in the memo FILE via the GitHub UI
    before merging — the body stays an empty-by-construction summary
    forever. Reading it here would either see nothing (if it never carried
    the block) or, worse, a stale mirror that silently diverges from the
    file the operator actually edited — the exact deadlock F7 Critical #1
    named. So the merged FILE, fetched via ``read_merged_memo`` at the
    PR's own merge commit, is the ONLY parse source.

    ``list_prs(state)`` -> parsed ``gh pr list --state <state> --json
    number,url,mergeCommit,files,body,closedAt --limit 100`` rows (fields
    verified on real ``gh 2.98`` output — see :func:`make_real_list_prs`).
    ``gh pr list`` has no path filter of its own, so every PR this function
    considers is filtered client-side to ones touching
    ``docs/adjudications/`` (:func:`_memo_paths`), and each such PR is
    asserted to touch EXACTLY ONE memo file (:func:`_only_memo_path`) — two
    is refused loudly, never guessed at.

    ``read_merged_memo(owner_repo, path, sha) -> str`` -> the memo file's
    text AT THE MERGE COMMIT, backed by ``gh api
    repos/{owner}/{repo}/contents/{path}?ref={sha}`` (base64-decoded — see
    :func:`make_real_read_merged_memo`); no checkout.

    Three outcomes per PR:

    * **A valid, filled decision block on a MERGED PR** -> one
      :class:`~sibyl.monitoring.shepherd_store.Adjudication` row whose
      ``identity`` comes FROM THE BLOCK's own four fields (never from a job
      lookup) — this is what makes the memo file a complete, self-contained
      record even with no side channel back to the original ``Verdict``.
      ``decided_at`` is the operator's raw text, parsed to epoch seconds
      (:func:`_parse_decided_at`); an unparseable ``decided_at`` downgrades
      the row to the malformed branch below rather than crash or silently
      accept an unusable timestamp.
    * **A malformed decision block on a MERGED PR** (missing/duplicate
      fence, missing field, blank identity field, bad ``decision``/
      ``chosen_option``, blank or unparseable ``decided_at``) -> one
      ``decision="parse_error"`` row (identity recovered from the shepherd
      job(s) this PR was opened for — the block itself can't be trusted for
      that) AND one page via :func:`_page_parse_error` (same durable ≤2-cap
      the store enforces everywhere else) — never a silent skip.
    * **A PR closed WITHOUT merging** -> one ``decision="withdrawn"`` row per
      identity the PR was ever opened or coalesced for (plural, unlike the two
      branches above: coalescing can tie more than one identity to a single
      ``pr_url``) — no page, no block to parse. **``gh pr list --state closed``
      does NOT exclude merged PRs** (panel F8, CN-1 — probed on the real
      binary: 6/6 rows came back MERGED); the withdrawn pass filters them out
      itself on ``mergeCommit``, and an earlier version of this very docstring
      asserting otherwise is what let the bug live.

    **Job closure (F7 #4).** For every row this function actually appends,
    it also appends a fresh
    :class:`~sibyl.monitoring.shepherd_store.ShepherdJob` snapshot with
    ``status="done"`` (merged, valid-or-malformed) or ``status="withdrawn"``
    (closed unmerged) for EVERY job tied to that ``pr_url`` — not just the
    one identity a merged row's Adjudication carries. This is what releases
    the ``(campaign, outcome)`` coalescing key: once closed,
    ``store.open_job_for(campaign, outcome)`` returns ``None`` again, so the
    next eligible verdict of that pair takes the pack -> new-PR path instead
    of being folded into an already-decided question.

    **Duplicate polls never re-append or re-page** (:func:`_already_recorded`,
    checked before the write and before paging): re-polling an
    already-recorded PR never writes a second row and never re-pages (NOT
    harmless — it would burn the durable ≤2-page cap on every repeat tick).
    It DOES still re-close jobs for that PR — idempotent when an earlier
    poll already closed them, and load-bearing when it didn't: a crash
    between ``append_adjudication`` and the matching closure call in an
    earlier poll leaves the row recorded but the job(s) "open" forever
    unless a later poll closes them here.

    **One terminal decision per identity (Ruling 14, task-9 fix round 1).**
    A valid MERGED decision and a WITHDRAWN closure both check
    ``store.adjudicated_identities()`` before writing: if the identity
    already carries a terminal decision from a DIFFERENT PR (a real,
    reachable race — a ``parse_error`` re-enters eligibility, so both an
    auto-drafted retry and the operator's own manual fix-PR can merge
    answers for the same identity), the second row is dropped, its jobs
    still close, and :func:`_page_conflicting_adjudication` surfaces the
    anomaly. First-wins, never fold-latest-wins: ``eligible()`` already
    keeps a terminally-adjudicated identity from getting a NEW PR through
    normal flow, so two answers can only mean two PRs raced to answer one
    question — a conflict to surface, never a supersede to honor.
    :meth:`~sibyl.monitoring.shepherd_store.ShepherdStore.append_adjudication`
    itself refuses a second terminal row for an already-adjudicated
    identity too (unreachable from this function after the check above,
    but a belt for any OTHER writer).

    **Returns a :class:`PollOutcome`, not a bare list (Ruling 18).** A
    conflict skip's PAGE is a detection under the exit contract that no list
    of rows can represent, so ``conflict_pages`` carries that count out for
    :func:`tick` to fold into ``TickStats.pages``. ``errors``/``skipped``
    carry CN-2's per-PR containment out the same way.

    **No single PR can wedge the poll (panel F8, CN-2).** Each PR is
    processed inside its own ``try``: a raise is logged at ERROR, counted in
    ``errors`` (which maps to exit `1`), and the loop continues; a PR with no
    matching shepherd job — the operator's own follow-up fix-PR, which
    :func:`_page_parse_error`'s body explicitly asks for — is SKIPPED with a
    warning, never raised. Before this, one such PR raised out of the merged
    pass, so the withdrawn pass never ran at all, on every tick, until the PR
    aged past ``--limit 100``.
    """
    merged = _poll_merged(
        store, list_prs=list_prs, read_merged_memo=read_merged_memo, transport=transport
    )
    withdrawn = _poll_withdrawn(store, list_prs=list_prs, transport=transport)
    return PollOutcome(
        rows=merged.rows + withdrawn.rows,
        conflict_pages=merged.conflict_pages + withdrawn.conflict_pages,
        errors=merged.errors + withdrawn.errors,
        skipped=merged.skipped + withdrawn.skipped,
    )


def make_real_list_prs(run_gh: RunProc) -> ListPrs:
    """Production ``list_prs`` backing (task-9 brief): ``gh pr list --state
    <state> --json number,url,mergeCommit,files,body,closedAt --limit 100``
    (fields verified against the real ``gh 2.98`` binary on this box — see
    the task-9 report). Returns the parsed JSON array UNFILTERED —
    ``poll_merged_adjudications`` itself does the ``docs/adjudications/``
    client-side filtering and the exactly-one-memo-file assertion; this
    factory's only job is running the command and parsing its JSON.
    """

    def _list_prs(state: str) -> list[dict[str, Any]]:
        proc = _run_ok(
            run_gh,
            [
                "gh",
                "pr",
                "list",
                "--state",
                state,
                "--json",
                "number,url,mergeCommit,files,body,closedAt",
                "--limit",
                "100",
            ],
            cwd=_REPO_ROOT,
            timeout_s=_GH_SUBPROC_TIMEOUT_S,
        )
        rows = json.loads(proc.stdout or "[]")
        return list(rows)

    return _list_prs


def make_real_read_merged_memo(run_gh: RunProc) -> ReadMergedMemo:
    """Production ``read_merged_memo`` backing (task-9 brief, F7 Critical
    #1): ``gh api repos/{owner}/{repo}/contents/{path}?ref={sha}`` — no
    checkout, so the plan's original "read the file, not the body" rationale
    survives without needing a working tree at the merge commit. Real ``gh
    api contents`` output wraps the file bytes as base64 in a ``"content"``
    JSON field (GitHub line-wraps it internally; ``base64.b64decode``
    tolerates the embedded newlines) — this is the ONLY place in this module
    that decodes it.
    """

    def _read_merged_memo(owner_repo: str, path: str, sha: str) -> str:
        proc = _run_ok(
            run_gh,
            ["gh", "api", f"repos/{owner_repo}/contents/{path}?ref={sha}"],
            cwd=_REPO_ROOT,
            timeout_s=_GH_SUBPROC_TIMEOUT_S,
        )
        doc = json.loads(proc.stdout)
        return base64.b64decode(doc["content"]).decode("utf-8")

    return _read_merged_memo


#: The single-runner claim (design §3.1: "`VerdictCollector`'s `try_lock`/
#: `exclusive` for the single-runner claim"). Deliberately a SEPARATE lock
#: file from the collector's `.collector.lock`: the two components share a
#: store directory but not a critical section — a shepherd tick that took the
#: collector's lock would stall verdict INGESTION for up to a full drafting
#: turn (600s), which is the one thing the collector's own lock exists to
#: keep short.
_LOCK_NAME = ".shepherd.lock"


@dataclass(frozen=True)
class TickStats:
    """What one :func:`tick` did — the CLI's (Task 10b) sole input for the
    0/42/1 exit contract.

    The mapping is deliberately total and ordered, so the wrapper never has
    to interpret::

        errors  > 0                      -> 1   (breakage outranks detection)
        else `detected`                  -> 42  (something needs the operator)
        else                             -> 0   (clean, quiet tick)

    Field notes where the name alone is ambiguous:

    * ``polled_rows`` — :class:`~sibyl.monitoring.shepherd_store.Adjudication`
      rows :func:`poll_merged_adjudications` APPENDED this tick (its return
      value). Since panel F8's CN-3 a Ruling-14 conflict skip appends a
      non-terminal ``conflict_ignored`` row, so it IS counted here — the
      counter's contract is "rows appended", and the skip now appends one.
    * ``eligible`` — how many verdicts passed :func:`shepherd_store.eligible`,
      not how many were acted on (at most one may be DRAFTED per tick).
    * ``prs`` — adjudication PRs STAGED: opened, or ADOPTED on crash recovery
      (a prior attempt that died between ``gh pr create`` and the job append).
      Either way this tick produced a job row pointing at a live PR, which is
      what "a PR staged" means in the exit contract.
    * ``pages``/``repages`` — CONFIRMED sends only (global constraint), split
      by the ``kind`` stamped in the store. ``pages`` also counts a per-
      identity DRAFT-FAILURE alarm, which is a confirmed send but has no job
      row to be stamped against (see :func:`_page_draft_failure`).
    * ``parse_errors`` — ``decision == "parse_error"`` rows among
      ``polled_rows`` (Ruling 14 carry, task-9 review Important #2). A parse
      error is a DETECTION, never a breakage: the row was written correctly;
      it is the operator's memo that needs fixing. It forces `42` even when
      the accompanying page was skipped because the identity's durable ≤2-page
      cap was already spent — the row is then the only trace there is.
    * ``errors`` — contained per-phase/per-identity failures. Each one was
      logged at ERROR (spec §3.4) and left its verdict eligible; the tick
      still ran every OTHER phase. Nonzero maps to `1`, which fires the unit's
      ``OnFailure=sibyl-alert@%N.service``.
    * ``max_stage_latency_s`` — the largest ``now - <ledger _at>`` over the
      identities this tick attached to a PR (opened, adopted, or coalesced
      onto an existing one), from ``verdicts.log``'s own raw ``_at`` stamps.
      ``None`` when nothing was staged, or when the ledger row carried no
      stamp (unmeasurable is never reported as zero).
    """

    polled_rows: int
    eligible: int
    prs: int
    refreshed: int
    pages: int
    repages: int
    parse_errors: int
    errors: int
    max_stage_latency_s: float | None

    @property
    def detected(self) -> bool:
        """Did this tick produce something the operator must look at?

        Exactly the exit contract's `42` clause, verbatim: "a PR staged, a
        confirmed page, or a parse-error row written". A ``refreshed`` count
        is deliberately NOT a detection — coalescing onto an already-open
        question mints no new decision surface and, by design, no page.
        """
        return bool(self.prs or self.pages or self.repages or self.parse_errors)


#: A tick that could not even take its lock for a reason that is NOT
#: contention — a permissions problem, a read-only or missing store
#: directory, an I/O error. Deliberately NOT the idle shape: idle means
#: "nothing to do", and reporting a broken instrument as "nothing to do" is
#: the exact class of silence this whole component exists to remove. Maps to
#: exit `1` through `errors`, which fires the unit's OnFailure alarm.
_LOCK_FAILURE_STATS = TickStats(0, 0, 0, 0, 0, 0, 0, 1, None)

#: What a tick that did nothing reports. A lock-out (another runner holds the
#: lock) and a genuinely empty tick are the SAME shape: they are distinguished
#: in the log, not in the stats. The exit contract reads both as `0` — nothing
#: staged, nothing broken — which is the honest call, because a lock-out is a
#: normal outcome of a 15-minute timer overlapping a slow tick, not a fault.
_IDLE_STATS = TickStats(0, 0, 0, 0, 0, 0, 0, 0, None)


@contextlib.contextmanager
def _exclusive(lock_path: Path) -> Iterator[None]:
    """Hold the shepherd's single-runner lock, releasing it even if the body
    raises. ``flock`` is released by the kernel when the fd closes, so a
    hard-killed tick cannot wedge the timer — an advisory lock left behind by
    a dead process is a classic way to silence a channel permanently
    (`verdict_collector.Collector.exclusive`, the idiom this mirrors)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _verdicts_with_stamps(store_dir: Path) -> tuple[list[Verdict], dict[Identity, float]]:
    """Read the collector's `verdicts.log` — the shepherd's ONLY input — and
    keep each identity's raw ``_at`` stamp alongside the parsed row.

    Two reasons this does not just call ``VerdictStore.read_verdicts()``:
    ``row_to_verdict`` drops ``_at`` (it is not a ``Verdict`` field), and
    that is the exact number ``max_stage_latency_s`` is defined against; and
    constructing a ``VerdictStore`` would name ``acks.log``, a file this
    module must never open (§3.1 store discipline, path-asserted in tests).
    ``strict=True`` matches `ShepherdStore`'s own asymmetry (Ruling 8): a
    silently dropped verdict row is a missed adjudication, not a duplicate
    page, so corruption must raise rather than shrink the input set.

    The EARLIEST stamp wins for a repeated identity, so a re-appended row
    (the collector's `conflict` path) can never reset the waiting clock.
    """
    rows = _read_records(store_dir / "verdicts.log", strict=True)
    verdicts: list[Verdict] = []
    stamps: dict[Identity, float] = {}
    for row in rows:
        v = row_to_verdict(row)
        verdicts.append(v)
        raw = row.get("_at")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            ident = ack_key(v)
            prior = stamps.get(ident)
            if prior is None or float(raw) < prior:
                stamps[ident] = float(raw)
    return verdicts, stamps


def _page_draft_failure(
    *,
    identity: Identity,
    campaign: str,
    outcome: str,
    reason: str,
    transport: TelegramTransport,
) -> bool:
    """One Telegram alarm for a verdict whose draft could not be produced
    (`PackContaminated`, `PackTooLarge`, `MemoLintError`, a `gh` failure).

    **Deliberately does NOT touch the store.** A job row is written only
    AFTER a successful ``gh pr create`` (spec §3.1), so a failed draft has no
    row for `append_page` to stamp and no durable ≤2 cap to share. The
    bounding argument is the one the spec already accepted for this class of
    failure: the tick also reports ``errors > 0``, so the unit exits `1` and
    its ``OnFailure=sibyl-alert@%N.service`` alarm fires at exactly the same
    cadence — this page adds detail to an alarm that was going to fire
    anyway, not a new flood axis. Recorded as a residual in the task-10a
    report.
    """
    headline = f"{campaign} {outcome} — adjudication draft failed"
    body = (
        f"run={_one_line(identity[0])} attempt={_one_line(identity[1])} "
        f"kind={_one_line(identity[2])}\n"
        f"Reason: {_one_line(reason)}\n"
        f"No PR was opened and no job was recorded; the verdict stays eligible "
        f"and the next tick retries it."
    )
    return bool(transport.send(headline, body))


def _stage_latency(stamps: dict[Identity, float], identity: Identity, now: float) -> float | None:
    at = stamps.get(identity)
    return None if at is None else now - at


def tick(
    root: Path,
    store_dir: Path,
    *,
    allowlist: set[Identity] | None,
    now: float | None = None,
    transport: TelegramTransport | None = None,
    list_prs: ListPrs | None = None,
    read_merged_memo: ReadMergedMemo | None = None,
    run_git: RunProc,
    run_gh: RunProc,
    invoke: _Invoke | None = None,
) -> TickStats:
    """One shepherd cycle — the single entry the systemd timer runs.

    Phases, in the order the design pins them:

    0. **Single-runner lock** (``store_dir/.shepherd.lock``). Held for the
       WHOLE tick. If another runner holds it this returns all-zero stats
       having made ZERO ``gh``/``claude``/Telegram calls — the seams are not
       even resolved until the lock is taken.
    1. **Poll merged adjudications — WRITER FIRST.** A PR merged since the
       last tick must close its job BEFORE eligibility is computed, or the
       next verdict of that same ``(campaign, outcome)`` gets coalesced onto
       a question the operator already answered instead of opening its own
       PR. This is the ordering `TestWriterFirst` discriminates.
    2. **Eligibility** (:func:`shepherd_store.eligible`) over the collector's
       ``verdicts.log``. Never consults ``acks.log``.
    3. **Coalesce**: a verdict whose ``(campaign, outcome)`` already has an
       OPEN job refreshes that PR (one marker comment) — no new PR, no page.
    4. **Draft — AT MOST ONE per tick.** A drafting turn is 600s and may
       retry once, so two in one tick would blow any sane systemd timeout;
       the 15-minute cadence picks up the next identity. Order is oldest
       ledger stamp first, so the longest-waiting question is never starved.
       The ATTEMPT consumes the tick's draft budget whether or not it
       succeeds — a failure is contained per-identity (logged at ERROR,
       ``errors += 1``, one alarm page, the identity stays eligible), never
       propagated, and never allowed to skip ahead to another identity's
       LLM turn inside the same timeout window.
    5. **Repage sweep** over open jobs (:func:`maybe_repage`'s 24h truth
       table), stamping the store only on a confirmed send.

    Containment is per phase and per identity, in both directions: a poll
    failure does not stop the draft phase (it runs first, so it cannot), and
    a draft failure does not stop the repage sweep. Nothing is swallowed —
    every contained failure is logged at ERROR and counted in
    :attr:`TickStats.errors`, which the CLI maps to exit `1`.

    ``run_git``/``run_gh`` are REQUIRED and have no in-module production
    default on purpose: this module must never itself reference
    ``subprocess.run`` (asserted by a module-source scan), so the process
    boundary is always the caller's explicit choice. Every other seam accepts
    ``None`` and resolves to its real backing (``TelegramTransport()``,
    :func:`make_real_list_prs`, :func:`make_real_read_merged_memo`, and
    :func:`draft_memo`'s own bare-``ClaudeCliClient`` path).
    """
    root = Path(root)
    store_dir = Path(store_dir)
    try:
        held = _exclusive(store_dir / _LOCK_NAME)
        held.__enter__()
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            # Contention only: another runner has it. Normal, quiet, exit 0.
            logger.info("another shepherd tick holds %s; skipping this one", _LOCK_NAME)
            return _IDLE_STATS
        # Anything else (EACCES, ENOTDIR, EIO, …) is a broken instrument, not
        # an idle tick — surface it rather than reporting a clean skip.
        logger.exception("shepherd could not take %s; this tick is BROKEN", _LOCK_NAME)
        return _LOCK_FAILURE_STATS
    try:
        return _tick_locked(
            root,
            store_dir,
            allowlist=allowlist,
            now=time.time() if now is None else now,
            transport=TelegramTransport() if transport is None else transport,
            list_prs=make_real_list_prs(run_gh) if list_prs is None else list_prs,
            read_merged_memo=(
                make_real_read_merged_memo(run_gh) if read_merged_memo is None else read_merged_memo
            ),
            run_git=run_git,
            run_gh=run_gh,
            invoke=invoke,
        )
    finally:
        held.__exit__(None, None, None)


def _tick_locked(
    root: Path,
    store_dir: Path,
    *,
    allowlist: set[Identity] | None,
    now: float,
    transport: TelegramTransport,
    list_prs: ListPrs,
    read_merged_memo: ReadMergedMemo,
    run_git: RunProc,
    run_gh: RunProc,
    invoke: _Invoke | None,
) -> TickStats:
    """:func:`tick`'s body, with the lock already held and every seam already
    resolved to a concrete callable. Split out so the lock's acquire/release
    is one unbroken ``try/finally`` with nothing else in it."""
    store = ShepherdStore(store_dir)
    polled_rows = parse_errors = errors = 0
    prs = refreshed = pages = repages = 0
    latencies: list[float] = []

    # --- 1. poll (WRITER FIRST) ------------------------------------------
    try:
        polled = poll_merged_adjudications(
            store,
            list_prs=list_prs,
            read_merged_memo=read_merged_memo,
            transport=transport,
        )
    except Exception:
        # Contained, not swallowed: the draft phase must still run (a broken
        # `gh` must not also freeze drafting), and `eligible()` still excludes
        # anything with an open job, so nothing can be double-staged because
        # of a poll that failed.
        logger.exception("shepherd poll phase failed; the remaining phases still run")
        errors += 1
    else:
        polled_rows = len(polled.rows)
        parse_errors = sum(1 for r in polled.rows if r.decision == "parse_error")
        # Panel F8, CN-2: a PR the poll could not process is contained to
        # that PR, but it is still a failure and must reach the exit contract
        # — `errors` maps to exit 1 and fires the unit's OnFailure alarm. A
        # `skipped` PR (no matching job) is deliberately NOT folded in: it is
        # the operator following the parse-error page's own printed remedy.
        errors += polled.errors
        if polled.skipped:
            logger.warning(
                "shepherd poll skipped %d PR(s) under %s with no matching job",
                polled.skipped,
                _ADJUDICATIONS_PREFIX,
            )
        # Ruling 18: a Ruling-14 conflict skip writes NO row, so without this
        # fold a real, confirmed "conflicting adjudication ignored" page went
        # out while the tick reported all-zero stats and `detected=False` —
        # a confirmed page is a detection, always.
        pages += polled.conflict_pages

    # --- 2. eligibility ---------------------------------------------------
    stamps: dict[Identity, float] = {}
    candidates: list[Verdict] = []
    try:
        verdicts, stamps = _verdicts_with_stamps(store_dir)
        candidates = eligible(verdicts, store=store, allowlist=allowlist)
        # `0.0` default = "treat an unstamped row as the oldest". Unreachable
        # in practice (`VerdictStore.append_verdict` always writes `_at`); if
        # a hand-edited row ever lacked one, drafting it FIRST is the safe
        # direction — it can only be starved, never duplicated.
        candidates.sort(key=lambda v: (stamps.get(ack_key(v), 0.0), ack_key(v)))
    except Exception:
        logger.exception("shepherd eligibility phase failed; the repage sweep still runs")
        errors += 1

    # --- 3/4. coalesce, then AT MOST ONE draft ---------------------------
    drafted = False
    for v in candidates:
        campaign = campaign_of(v)
        if campaign is None:  # pragma: no cover - `eligible` already excludes these
            continue
        identity = ack_key(v)
        try:
            open_job = store.open_job_for(campaign, v.outcome)
        except Exception:
            # A corrupt/unreadable jobs ledger must not take the whole tick
            # down: the repage sweep and the already-completed poll still
            # stand. Skipping the identity is the fail-CLOSED direction —
            # without a trustworthy coalescing answer, drafting could open a
            # duplicate PR for a question that already has one.
            logger.exception("could not read the coalescing state for %r", identity)
            errors += 1
            continue
        if open_job is not None:
            try:
                refresh_pr(open_job, v, run_gh=run_gh)
            except Exception:
                logger.exception("shepherd refresh failed for %r", identity)
                errors += 1
                continue
            refreshed += 1
            latency = _stage_latency(stamps, identity, now)
            if latency is not None:
                latencies.append(latency)
            continue

        if drafted:
            continue
        drafted = True
        try:
            pack = assemble(
                campaign,
                v,
                [root / v.source],
                store.adjudications(campaign),
                root=root,
            )
            memo_text, _model_id = draft_memo(pack, invoke=invoke)
            pr_url = open_adjudication_pr(
                memo_text,
                identity=identity,
                campaign=campaign,
                outcome=v.outcome,
                run_git=run_git,
            )
        except Exception as exc:
            logger.exception("shepherd draft failed for %r; it stays eligible", identity)
            errors += 1
            if _page_draft_failure(
                identity=identity,
                campaign=campaign,
                outcome=v.outcome,
                reason=f"{type(exc).__name__}: {exc}",
                transport=transport,
            ):
                pages += 1
            continue

        job = ShepherdJob(
            identity=identity,
            campaign=campaign,
            outcome=v.outcome,
            pr_url=pr_url,
            created_at=now,
            paged_at=None,
            repaged_at=None,
            status="open",
        )
        prs += 1
        try:
            store.append_job(job)
        except Exception:
            # The PR is real and already on GitHub; only its job row failed.
            # Recovery is automatic and already tested: the next tick finds
            # the identity still eligible (no open job), re-derives the SAME
            # deterministic branch, and `open_adjudication_pr` ADOPTS the
            # existing PR rather than opening a second one
            # (`TestRestartDrill::…adopts_the_pr`). Paging is skipped here
            # because `append_page` would have nothing to stamp.
            logger.exception("PR %s staged but its job row could not be written", pr_url)
            errors += 1
            continue
        latency = _stage_latency(stamps, identity, now)
        if latency is not None:
            latencies.append(latency)

        if page(job, v, transport=transport):
            try:
                store.append_page(identity, at=now, kind="initial")
            except (PageCapExceeded, ValueError):
                # Unreachable via a job appended one statement ago; if it ever
                # fires, the send already happened and the ledger disagrees —
                # exactly the kind of thing that must be loud, not absorbed.
                logger.exception("could not stamp the initial page for %r", identity)
                errors += 1
            else:
                pages += 1

    # --- 5. repage sweep --------------------------------------------------
    try:
        open_jobs = sorted(store.jobs(), key=lambda j: j.identity)
    except Exception:
        logger.exception("could not read the jobs ledger for the repage sweep")
        errors += 1
        open_jobs = []
    for job in open_jobs:
        if job.status != "open":
            continue
        # Same inference `maybe_repage`'s docstring pins for its caller, read
        # off the SAME immutable job object that was passed in.
        kind: Literal["initial", "repage"] = "initial" if job.paged_at is None else "repage"
        try:
            sent = maybe_repage(job, now=now, transport=transport)
        except Exception:
            logger.exception("repage sweep failed for %r", job.identity)
            errors += 1
            continue
        if not sent:
            continue
        try:
            store.append_page(job.identity, at=now, kind=kind)
        except (PageCapExceeded, ValueError):
            logger.exception("confirmed repage for %r could not be stamped", job.identity)
            errors += 1
            continue
        if kind == "initial":
            pages += 1
        else:
            repages += 1

    stats = TickStats(
        polled_rows=polled_rows,
        eligible=len(candidates),
        prs=prs,
        refreshed=refreshed,
        pages=pages,
        repages=repages,
        parse_errors=parse_errors,
        errors=errors,
        max_stage_latency_s=max(latencies) if latencies else None,
    )
    if undelivered_detection(stats):
        # Panel F8, CN-9. `page()` returns False when the transport declined
        # (`TelegramTransport.send` swallows every failure and returns False —
        # it never raises), and that path stamps nothing, counts no page, and
        # counts no ERROR. With `prs=1` the tick is still `detected`, so it
        # exits 42 -> `SuccessExitStatus=42` -> `Result=success` -> OnFailure
        # never fires: `prs=1 pages=0 errors=0`, every 15 minutes, for the
        # length of a Telegram outage, with every unit green. Note the
        # asymmetry that makes it a defect rather than a posture — the
        # draft-FAILURE path increments `errors` regardless of its page
        # outcome, so during the SAME outage a broken draft alerts and a
        # successful draft with a broken pager does not. This warning (and
        # the CLI's matching stdout line) makes `detected ∧ nothing delivered`
        # greppable in the journal instead of invisible.
        logger.warning(
            "shepherd DETECTED something (prs=%d parse_errors=%d) but delivered NO page "
            "(pages=0 repages=0) — the operator has not been told; check the transport",
            stats.prs,
            stats.parse_errors,
        )
    return stats


def undelivered_detection(stats: TickStats) -> bool:
    """Did this tick detect something the operator must look at and deliver
    NOTHING? (Panel F8, CN-9 — see the warning at the end of `_tick_locked`
    for the failure mode.) Shared by the tick's journal warning and the CLI's
    stdout line so the two can never disagree about what counts."""
    return bool(stats.detected and (stats.pages + stats.repages) == 0)


def pending_summary(*, store_dir: Path, allowlist: set[Identity] | None = None) -> str | None:
    """Read-only projection of unadjudicated verdicts for the launch
    touchpoint annotation (design §7), or ``None`` when there is nothing
    pending::

        2 unadjudicated verdict(s): RSI-A7 TERMINAL (PR <url>), RSI-A8 VOID (no PR yet)

    Two populations, deliberately both: verdicts with an OPEN job (a decision
    surface exists and is waiting on the operator) and eligible verdicts with
    no job yet (the shepherd has not drafted them — a pending launch should
    still see them). They cannot overlap: :func:`shepherd_store.eligible`
    already excludes identities holding an open job.

    Writes nothing and takes no lock — it is safe to call while a tick runs.
    It MAY raise (a corrupt ledger is not something to paper over); being
    fail-open is the CALLER's contract, and `scripts/rsi_launch_preflight.py`
    (Task 11) owns it: on any error it prints "verdict annotation
    unavailable" and the launch proceeds.
    """
    store_dir = Path(store_dir)
    store = ShepherdStore(store_dir)
    entries: list[tuple[str, str, str]] = [
        (j.campaign, j.outcome, f"PR {j.pr_url}") for j in store.jobs() if j.status == "open"
    ]
    verdicts, _stamps = _verdicts_with_stamps(store_dir)
    for v in eligible(verdicts, store=store, allowlist=allowlist):
        campaign = campaign_of(v)
        if campaign is None:  # pragma: no cover - `eligible` already excludes these
            continue
        entries.append((campaign, v.outcome, "no PR yet"))
    if not entries:
        return None
    entries.sort()
    body = ", ".join(f"{campaign} {outcome} ({detail})" for campaign, outcome, detail in entries)
    return f"{len(entries)} unadjudicated verdict(s): {body}"
