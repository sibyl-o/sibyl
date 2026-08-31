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
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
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
    verdict_outcome_from_pack,
)
from sibyl.monitoring.shepherd_pack import Pack
from sibyl.monitoring.shepherd_store import Adjudication, Identity, ShepherdJob, ShepherdStore
from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_scan import ack_key
from sibyl.monitoring.verdict_transport import TelegramTransport
from sibyl.optim.pr_writer import extract_pr_url, scrubbed_env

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

#: The refresh_pr coalescing marker (design §3.1). `gh pr comment --edit-last
#: --create-if-none` (verified against the real `gh 2.98` installed on this
#: box) upserts against the AUTHENTICATED USER's own last comment on the PR
#: — which is always this marker comment, because this module is the only
#: thing that ever posts a PR *comment* (the decision itself lives in the
#: memo FILE, never a comment or the PR body) — so "edit our last comment"
#: and "edit the marker comment" coincide without needing to list and
#: pattern-match comments first.
_COALESCE_MARKER = "<!-- shepherd-coalesce -->"

#: 24h — both the repage threshold (paged, unrepaged, >24h) and the
#: stranded-initial threshold (never confirmed-paged, job >24h old) share
#: this one constant (task-8 brief's truth table).
_PAGE_DUE_AFTER_S = 24.0 * 3600.0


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
        _run_ok(
            run_git,
            ["git", "push", "-u", "origin", branch],
            cwd=tmp,
            timeout_s=_GIT_SUBPROC_TIMEOUT_S,
        )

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


def refresh_pr(job: ShepherdJob, verdict: Verdict, *, run_gh: RunProc) -> None:
    """Per-``(campaign, outcome)`` coalescing (design §3.1): while a job for
    that pair is OPEN, a new eligible verdict of the same pair updates the
    existing PR instead of opening a second one — by upserting ONE marker
    comment (:data:`_COALESCE_MARKER` + the new verdict's identity fields)
    rather than touching the memo file or the PR itself.

    Implemented as a single ``gh pr comment <pr_url> --edit-last
    --create-if-none --body <text>`` call: the FIRST ``refresh_pr`` for a
    job creates the marker comment (no prior comment from this module's own
    identity exists); every subsequent call edits that same comment in
    place. Never a second comment, never a page — a coalesced verdict is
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
    _run_ok(
        run_gh,
        ["gh", "pr", "comment", job.pr_url, "--edit-last", "--create-if-none", "--body", body],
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
    headline = f"{job.campaign} {job.outcome} — {verdict.headline}"
    body = (
        f"PR: {job.pr_url}\n"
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
    merge_commit_sha)` as a duplicate. Checked BEFORE any work for a PR
    (job closure, paging) — not just before the store write itself — so a
    duplicate poll of an already-recorded PR is a full no-op: re-running
    job closure is merely wasteful (folding makes it idempotent), but
    re-running the parse-error page would burn the durable ≤2-page cap on
    every repeat tick for no reason."""
    return any(
        (a.identity, a.merge_commit_sha) == (identity, merge_commit_sha)
        for a in store.adjudications()
    )


def _close_job(store: ShepherdStore, job: ShepherdJob, *, status: str) -> None:
    """Append a fresh closing row for ONE job. A job already at `status` is
    skipped rather than re-appended — harmless either way (folding keeps
    the same result), but avoids padding the ledger with no-op rows on a
    duplicate poll that still reached this far for some OTHER identity's
    row."""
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
) -> None:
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
    """
    kind: Literal["initial", "repage"] | None
    if job.paged_at is None:
        kind = "initial"
    elif job.repaged_at is None:
        kind = "repage"
    else:
        kind = None
    if kind is None:
        return
    if bool(transport.send(headline, body)):
        store.append_page(job.identity, at=time.time(), kind=kind)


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
        f"PR: {pr_url}\n"
        f"Parse error: {reason}\n"
        f"The decision block in the merged memo file could not be read. Fix it "
        f"in a follow-up PR touching the same file."
    )
    _page_best_effort(store, job=job, headline=headline, body=body, transport=transport)


def _page_conflicting_adjudication(
    store: ShepherdStore, *, job: ShepherdJob, pr_url: str, transport: TelegramTransport
) -> None:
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
    """
    headline = f"{job.campaign} {job.outcome} — conflicting adjudication ignored"
    body = (
        f"PR: {pr_url}\n"
        f"This identity already has a terminal adjudication on record. The "
        f"ledger keeps the FIRST decision — this conflicting one was ignored."
    )
    _page_best_effort(store, job=job, headline=headline, body=body, transport=transport)


def _poll_merged(
    store: ShepherdStore,
    *,
    list_prs: ListPrs,
    read_merged_memo: ReadMergedMemo,
    transport: TelegramTransport,
) -> list[Adjudication]:
    out: list[Adjudication] = []
    for pr in list_prs("merged"):
        if not _memo_paths(pr):
            continue
        path = _only_memo_path(pr)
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
            assert decided_at is not None
            identity = parsed.identity
            if _already_recorded(store, identity, sha):
                continue
            if identity in store.adjudicated_identities():
                # Ruling 14 (task-9 fix round 1): a SECOND PR merging an
                # answer for an identity that already has a terminal
                # decision elsewhere. `_already_recorded` above already
                # ruled out "same (identity, merge_commit_sha)" — reaching
                # here means a DIFFERENT merge sha answers the same
                # question. First-wins: no second row, jobs still close
                # (their story is over either way), operator paged.
                primary = _primary_job_for_pr(store, pr_url)
                if primary is None:
                    raise RuntimeError(
                        f"merged PR {pr_url!r} answers already-adjudicated "
                        f"identity {identity!r} and has no matching shepherd "
                        "job to page through"
                    )
                if primary.status != "open":
                    # No adjudication row is ever written for a conflict
                    # (that's the whole point), so there's nothing in the
                    # ledger for `_already_recorded` to dedup a REPEAT poll
                    # of this PR against. Job status stands in instead: a
                    # non-"open" job here means an EARLIER poll already
                    # closed it and paged once — skip entirely rather than
                    # re-close (harmless) and re-page (burns the cap on
                    # every future tick forever).
                    continue
                _close_jobs_for_pr(store, pr_url=pr_url, status="done")
                _page_conflicting_adjudication(
                    store, job=primary, pr_url=pr_url, transport=transport
                )
                continue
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
            out.append(row)
            _close_jobs_for_pr(store, pr_url=pr_url, status="done")
            continue

        # Malformed: identity can't be trusted from the text (that's what
        # "malformed" means here), so it comes from the job(s) this PR was
        # opened/coalesced for instead (deterministic pick among coalesced
        # identities sharing one `pr_url`).
        primary = _primary_job_for_pr(store, pr_url)
        if primary is None:
            raise RuntimeError(
                f"merged PR {pr_url!r} under {path!r} has a malformed decision "
                f"block ({parsed.reason}) and no matching shepherd job to "
                "recover an identity from"
            )
        identity = primary.identity
        if _already_recorded(store, identity, sha):
            continue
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
        out.append(row)
        # Close BEFORE paging: `append_page` (inside `_page_parse_error`)
        # re-appends a job snapshot copying `current.status` off the
        # freshest fold — closing first means that fold already sees
        # "done", so the page's own re-append can never resurrect "open".
        _close_jobs_for_pr(store, pr_url=pr_url, status="done")
        _page_parse_error(
            store, job=primary, pr_url=pr_url, reason=parsed.reason, transport=transport
        )
    return out


def _poll_withdrawn(
    store: ShepherdStore, *, list_prs: ListPrs, transport: TelegramTransport
) -> list[Adjudication]:
    out: list[Adjudication] = []
    for pr in list_prs("closed"):
        if not _memo_paths(pr):
            continue
        path = _only_memo_path(pr)
        campaign = _campaign_from_memo_path(path)
        pr_url = str(pr["url"])
        jobs = sorted(store.jobs_for_pr(pr_url), key=lambda j: j.identity)
        if not jobs:
            raise RuntimeError(
                f"closed (unmerged) PR {pr_url!r} under {path!r} has no matching "
                "shepherd job to withdraw"
            )
        closed_raw = str(pr.get("closedAt") or "")
        decided_at = _parse_decided_at(closed_raw) if closed_raw else time.time()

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
                continue
            if job.identity in store.adjudicated_identities():
                # Ruling 14: this identity's real decision already lives
                # on a different PR — a withdrawal can never supersede it.
                if job.status != "open":
                    # Same idempotency reasoning as `_poll_merged`'s
                    # conflict branch: no adjudication row is ever written
                    # here for `_already_recorded` to dedup a repeat poll
                    # against, so job status is the signal that an EARLIER
                    # poll already closed and paged this one.
                    continue
                _close_job(store, job, status="done")
                _page_conflicting_adjudication(store, job=job, pr_url=pr_url, transport=transport)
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
    return out


def poll_merged_adjudications(
    store: ShepherdStore,
    *,
    list_prs: ListPrs,
    read_merged_memo: ReadMergedMemo,
    transport: TelegramTransport,
) -> list[Adjudication]:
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
    * **A PR closed WITHOUT merging** (``gh pr list --state closed``, which
      already excludes merged PRs in GitHub's own state model) -> one
      ``decision="withdrawn"`` row per identity the PR was ever opened or
      coalesced for (plural, unlike the two branches above: coalescing can
      tie more than one identity to a single ``pr_url``) — no page, no
      block to parse.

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

    **Duplicate polls are a full no-op** (:func:`_already_recorded`, checked
    before any work): re-polling an already-recorded PR neither re-closes
    jobs (harmless but wasteful) nor re-pages (NOT harmless — it would burn
    the durable ≤2-page cap on every repeat tick).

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
    """
    out: list[Adjudication] = []
    out.extend(
        _poll_merged(
            store, list_prs=list_prs, read_merged_memo=read_merged_memo, transport=transport
        )
    )
    out.extend(_poll_withdrawn(store, list_prs=list_prs, transport=transport))
    return out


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
