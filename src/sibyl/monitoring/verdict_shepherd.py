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

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sibyl.claude_cli import ClaudeCliClient
from sibyl.monitoring.shepherd_memo import (
    MemoLintError,
    build_prompt,
    lint_memo,
    verdict_outcome_from_pack,
)
from sibyl.monitoring.shepherd_pack import Pack
from sibyl.monitoring.shepherd_store import Identity, ShepherdJob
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
