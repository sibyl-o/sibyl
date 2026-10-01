"""Idle-time PR reconciliation for the autonomous dev loop.

The worker's inline auto-merge (:func:`sibyl.dispatch.automerge.maybe_automerge`)
blocks on ``gh pr checks --watch``. When the *full* remote CI goes red — most
often an **unrelated-shard flake** on a diff the local ``just pre-push`` gate
couldn't see (pre-push runs only the diff's tests; remote CI runs every shard)
— it returns ``ci_failed``, pings the operator, and moves on. Nothing reruns
the flake, so a perfectly green-able PR sits red until a human reruns it. That
human nudge is the one spot the loop still needs you (e.g. #720/AD-19: a
``scripts/``-only diff felled by the NFL single-class-fold flake in the
``domains`` shard).

This module closes that spot. It runs in the worker's **idle path** (queue
empty), never on the task hot-path, so it can't block task throughput:

    for each of the worker's own still-OPEN PRs:
        gather CI checks (fail-closed: no check evidence ⇒ never merge)
        - all green   → if safe-path + automerge on + no operator decision
                        pending: squash-merge (finish the job the inline path
                        couldn't, because it can't wait out a rerun)
        - some red    → classify every failing check:
              flake   := a test shard whose scope the PR's diff does NOT touch,
                         or an inherently-infra-flaky shard (ocaml/_opam,
                         test-deep/torch-load, integration/DB)
              genuine := a deterministic gate (lint/typecheck/secret-scan/…), a
                         test shard the diff DOES touch, or anything we can't
                         confidently prove unrelated
            • every failing check is a flake AND its run is still at attempt 1
              → ``gh run rerun --failed`` that run once
            • otherwise (any genuine failure, a flake whose run already reran,
              or a flake with no resolvable run id) → escalate (journal the
              verdict; the inline path already pinged the operator).
        - still running → wait; the next idle tick revisits.

**Safety invariants (load-bearing):**

1. *Never merge without positive green evidence.* MERGE requires every check to
   be ``pass``/``skipping`` AND at least one real ``pass``, with zero
   ``fail``/``cancel``/``pending``/unknown buckets. An empty or un-fetchable
   check set is treated as "no evidence" → never MERGE (mirrors
   ``automerge.classify_diff``'s empty→needs_human default-deny). This closes
   the only hole adversarial review could find: a transient ``gh pr checks``
   error returning an empty list must not read as "green".

2. *The merge gate is independent of the flake classifier.* A misclassified
   genuine-failure-as-flake costs at most one wasted CI rerun — never a bad
   merge — because rerun→merge spans two idle ticks and the real failure stays
   red on the second tick (the classifier only ever decides rerun-vs-escalate).

3. *Respect operator authority (ADR-005).* Reconcile never merges a PR the
   operator has explicitly confirmed/denied via Telegram — those are owned by
   the chatops consumer. A merely *pending* request is not blocking: a safe-path
   diff is auto-merge by policy regardless (the inline path merges safe+green
   silently); the ping was only sent because CI was transiently red.

4. *Single-flight.* A Postgres advisory lock serialises reconcile so the Mac
   supervisor's concurrent workers (CONCURRENCY=3) can't double-rerun /
   double-merge the same PRs.

Pure decision functions (:func:`classify_failure`, :func:`decide`) are unit
tested exhaustively; :func:`reconcile_open_prs` wraps the ``gh`` CLI behind an
injectable runner so the orchestration is testable without GitHub.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any

from sibyl.dispatch import automerge
from sibyl.dispatch.queue import DispatchQueue, DispatchTask

logger = logging.getLogger(__name__)

# Opt-in mirror of the worker's other gates. Reconcile runs inside the
# already-opt-in worker (SIBYL_DISPATCH_WORKER=1), and its only *actions* are
# reruns (re-running CI — no capital, no merge) and — guarded additionally by
# the inline automerge opt-in — squash-merges of already-green safe-path PRs.
# Default on, but a single env flips it off if it ever misbehaves.
RECONCILE_ENABLED = os.environ.get("SIBYL_AUTODEV_RECONCILE", "1") == "1"
# Don't trawl the whole history every idle tick: only PRs from recently-acted
# tasks, capped. Reconcile fires every ~2 min, so it revisits naturally.
RECONCILE_WINDOW_HOURS = int(os.environ.get("SIBYL_AUTODEV_RECONCILE_WINDOW_H", "72"))
RECONCILE_MAX_PRS = int(os.environ.get("SIBYL_AUTODEV_RECONCILE_MAX_PRS", "15"))

# Constant key for pg_try_advisory_lock — single-flight across concurrent
# supervisor workers + the systemd oneshot.
_ADVISORY_LOCK_KEY = 0x5B17_EC04  # "SIByL rEConcile"

FLAKE = "flake"
GENUINE = "genuine"

# Verdict → action vocabulary (what reconcile decided to do this tick).
RERUN = "rerun"
MERGE = "merge"
ESCALATE = "escalate"
WAIT = "wait"
NOOP = "noop"

_RUN_ID_RE = re.compile(r"/runs/(\d+)")
# A `test (<shard>, <space-separated test paths>)` matrix job. We only read the
# shard TOKEN (group 1) — never the displayed path list, which gh truncates
# with an ellipsis (under-scoping a truncated name would misclassify a genuine
# break as a flake). Scope comes from the static _SHARD_SCOPE map below.
_SCOPED_TEST_RE = re.compile(r"^test\s*\((?P<shard>[^,]+),", re.IGNORECASE)
_NON_DOMAINS_PART_RE = re.compile(r"non-domains-[1-9][0-9]*")

# Deterministic gates: they don't meaningfully flake, so a failure is real —
# escalate, never auto-rerun-then-merge. Matched as case-insensitive substrings
# of the check name.
_DETERMINISTIC_MARKERS = (
    "secret-scan",
    "gitguardian",
    "workflow-lint",
    "lint",  # "Test | lint" (ruff check/format) — deterministic
    "typecheck",
    "config-validate",
    "bandit",
    "openapi",
    "drift",
)
# Inherently infra-flaky shards: ocaml (_opam stale-dir), test-deep
# (torch/Mamba load + 30s startup), integration (DB/network). A failure here is
# treated as infra noise → rerun once. (If the diff *does* break these, the
# rerun stays red and the second tick escalates — never a bad merge.)
_FLAKY_INFRA_MARKERS = ("ocaml", "test-deep", "integration")

# Static mirror of the ci.yml test matrix, keyed by the (never-truncated) shard
# token. Each entry is the repo path-prefixes whose change could legitimately
# make that shard fail. `non-domains` is scoped by COMPLEMENT (handled in
# classify_failure) since it runs "everything under tests/unit except domains".
_SHARD_SCOPE = {
    "domains": ("tests/unit/domains", "src/sibyl/domains"),
}
_SRC_ROOT = "src/sibyl"
_TEST_ROOT = "tests/unit"
_DOMAINS_SUBTREE = ("src/sibyl/domains", "tests/unit/domains")


@dataclass
class Check:
    """One CI check as reported by ``gh pr checks --json``."""

    name: str
    bucket: str  # pass | fail | pending | skipping | cancel
    link: str = ""
    workflow: str = ""

    @property
    def is_pass(self) -> bool:
        return self.bucket == "pass"

    @property
    def is_ok(self) -> bool:
        # The ONLY mergeable states. "skipping" = a legitimately-skipped job
        # (conditional / paths-ignore), not a failure.
        return self.bucket in ("pass", "skipping")

    @property
    def is_fail(self) -> bool:
        # "cancel" counts as failing on purpose: a cancelled run never produced
        # a green verdict, so it must route through classify→rerun/escalate
        # rather than fall through to MERGE.
        return self.bucket in ("fail", "cancel")

    @property
    def is_pending(self) -> bool:
        return self.bucket in ("pending", "")

    @property
    def run_id(self) -> str | None:
        m = _RUN_ID_RE.search(self.link or "")
        return m.group(1) if m else None


@dataclass
class ReconcileDecision:
    action: str  # rerun | merge | escalate | wait | noop
    detail: str
    rerun_run_ids: list[str] = field(default_factory=list)
    verdicts: dict[str, str] = field(default_factory=dict)  # check name → flake|genuine


# ---------------------------------------------------------------------------
# Pure classification
# ---------------------------------------------------------------------------


def _norm(path: str) -> str:
    return PurePosixPath(path.strip().lstrip("./")).as_posix()


def _under(path: str, prefix: str) -> bool:
    """True iff ``path`` is ``prefix`` or lies beneath it (or contains it — a
    changed *directory* that contains the prefix)."""
    p, q = _norm(path), _norm(prefix)
    if not p or not q:
        return False
    return p == q or p.startswith(q.rstrip("/") + "/") or q.startswith(p.rstrip("/") + "/")


def _diff_touches(changed_paths: Iterable[str], scope: Iterable[str]) -> bool:
    cps = [c for c in changed_paths if c and c.strip()]
    scopes = [s for s in scope if s]
    return any(_under(cp, s) for cp in cps for s in scopes)


def _touches_non_domains(changed_paths: Iterable[str]) -> bool:
    """True iff the diff touches any code the non-domains shard runs: a path
    under ``src/sibyl`` or ``tests/unit`` that is NOT inside the domains subtree
    (the non-domains shard = "everything under tests/unit except domains")."""
    for cp in changed_paths:
        if not cp or not cp.strip():
            continue
        in_root = _under(cp, _SRC_ROOT) or _under(cp, _TEST_ROOT)
        in_domains = any(_under(cp, d) for d in _DOMAINS_SUBTREE)
        if in_root and not in_domains:
            return True
    return False


def classify_failure(check_name: str, changed_paths: Iterable[str]) -> str:
    """Classify one failing check as :data:`FLAKE` or :data:`GENUINE`.

    Conservative by construction — when in doubt, ``GENUINE`` (escalate to a
    human) rather than ``FLAKE`` (auto-rerun). The only thing a wrong ``FLAKE``
    can cost is one CI rerun; a wrong ``GENUINE`` just pages a human who'd have
    looked anyway.
    """
    name = check_name.strip().lower()
    changed = list(changed_paths)

    # 1. Deterministic gates don't flake → a failure is real.
    if any(marker in name for marker in _DETERMINISTIC_MARKERS):
        return GENUINE

    # 2. Scoped test shard → flake iff the diff can't have touched its scope.
    #    Scope comes from the static map keyed on the (untruncatable) shard
    #    token, NOT the displayed (ellipsizable) path list.
    m = _SCOPED_TEST_RE.match(check_name.strip())
    if m:
        shard = m.group("shard").strip().lower()
        # `non-domains-<N>` are the parts ci.yml splits non-domains into (2026-10-01).
        # Each runs a subset of the complement, so the complement is a conservative
        # scope: a part is a flake only when the diff touches no non-domains code at all.
        if shard == "non-domains" or _NON_DOMAINS_PART_RE.fullmatch(shard):
            return GENUINE if _touches_non_domains(changed) else FLAKE
        scope = _SHARD_SCOPE.get(shard)
        if scope is not None:
            return GENUINE if _diff_touches(changed, scope) else FLAKE
        # Unknown / future shard token — can't prove unrelated → escalate.
        return GENUINE

    # 3. Inherently infra-flaky shard (ocaml/test-deep/integration) → flake.
    if any(marker in name for marker in _FLAKY_INFRA_MARKERS):
        return FLAKE

    # 4. Unknown check → escalate (don't auto-rerun something we don't model).
    return GENUINE


def decide(
    checks: list[Check],
    changed_paths: list[str],
    *,
    safe: bool,
    automerge_enabled: bool,
    run_attempts: dict[str, int],
) -> ReconcileDecision:
    """Pure reconcile decision for one PR. No I/O.

    ``run_attempts`` maps each failing check's run id → its GitHub run attempt,
    so the one-rerun bound is enforced **per run** (a multi-workflow PR can have
    a fresh flake on one run while another already reran). The bound is
    GitHub-native, so it holds across worker restarts with no DB state.

    MERGE is fail-closed: it requires every check ``pass``/``skipping`` with at
    least one real ``pass`` — an empty or indeterminate check set never merges.
    """
    if not checks:
        # No CI evidence at all → never auto-merge (could be a transient gh
        # fetch error, or a PR with no checks). Leave it for the next tick.
        return ReconcileDecision(NOOP, "no checks reported — refusing to auto-merge")

    failing = [c for c in checks if c.is_fail]
    pending = [c for c in checks if c.is_pending]

    if failing:
        if pending:
            # CI still settling — wait for it to finish before deciding whether
            # to rerun (also avoids `gh run rerun` rejecting an incomplete run).
            return ReconcileDecision(
                WAIT, f"{len(pending)} check(s) still running alongside failures"
            )
        verdicts = {c.name: classify_failure(c.name, changed_paths) for c in failing}
        genuine = sorted(n for n, v in verdicts.items() if v == GENUINE)
        if genuine:
            return ReconcileDecision(
                ESCALATE, f"genuine failure(s): {', '.join(genuine)}", verdicts=verdicts
            )
        # Every failing check looks like a flake. Require a run id for EACH so
        # we never report RERUN while silently leaving a no-id flake unretried.
        if any(c.run_id is None for c in failing):
            return ReconcileDecision(
                ESCALATE, "flake(s) without a resolvable run id — escalating", verdicts=verdicts
            )
        uniq_run_ids = sorted({c.run_id for c in failing if c.run_id})
        to_rerun = [rid for rid in uniq_run_ids if run_attempts.get(rid, 1) <= 1]
        if not to_rerun:
            return ReconcileDecision(
                ESCALATE, "flake(s) survived their one rerun — escalating", verdicts=verdicts
            )
        return ReconcileDecision(
            RERUN,
            f"flake(s) on unrelated/infra shard(s): {', '.join(sorted(verdicts))}",
            rerun_run_ids=to_rerun,
            verdicts=verdicts,
        )

    # Nothing failing.
    if pending:
        return ReconcileDecision(WAIT, f"{len(pending)} check(s) still running")

    # Nothing failing, nothing pending. Fail-closed merge gate: require every
    # check explicitly green (pass|skipping) AND at least one real pass — an
    # unknown bucket or a wholly-skipped set is NOT positive green evidence.
    if not all(c.is_ok for c in checks) or not any(c.is_pass for c in checks):
        return ReconcileDecision(NOOP, "indeterminate check state — refusing to auto-merge")
    if safe and automerge_enabled:
        return ReconcileDecision(MERGE, "all checks green; safe-path diff")
    return ReconcileDecision(
        NOOP, "green but not auto-mergeable (needs_human diff or automerge off)"
    )


# ---------------------------------------------------------------------------
# gh I/O wrappers (thin; orchestration is what gets the injectable runner)
# ---------------------------------------------------------------------------

# A gh runner returns (returncode, stdout, stderr).
GhRunner = Callable[[list[str]], "tuple[int, str, str]"]


def _gh_json(gh_runner: GhRunner, args: list[str]) -> object | None:
    """Parse a gh ``--json`` invocation's stdout. Returns ``None`` on a gh
    error with no parseable output. NB: we parse stdout REGARDLESS of return
    code — ``gh pr checks --json`` can exit non-zero (check-status signalling)
    while still emitting valid JSON; discarding that would be unsafe."""
    _rc, out, _err = gh_runner(args)
    out = (out or "").strip()
    if not out:
        return None
    try:
        parsed: object = json.loads(out)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed


def _pr_state(gh_runner: GhRunner, pr: str) -> str | None:
    data = _gh_json(gh_runner, ["pr", "view", pr, "--json", "state"])
    return data.get("state") if isinstance(data, dict) else None


def _pr_checks(gh_runner: GhRunner, pr: str) -> list[Check] | None:
    """The PR's CI checks, or ``None`` if they could not be fetched.

    ``None`` (gh error / unparseable) is distinct from ``[]`` (a PR with
    genuinely zero registered checks): the caller skips on ``None`` (no
    evidence → never act), while ``[]`` flows into :func:`decide` which
    default-denies a merge with no checks. Either way an un-fetchable check
    list can never read as 'green'."""
    data = _gh_json(gh_runner, ["pr", "checks", pr, "--json", "name,bucket,state,link,workflow"])
    if data is None:
        return None
    if not isinstance(data, list):
        return None
    out: list[Check] = []
    for c in data:
        if not isinstance(c, dict):
            continue
        out.append(
            Check(
                name=str(c.get("name", "")),
                bucket=str(c.get("bucket", "")),
                link=str(c.get("link", "")),
                workflow=str(c.get("workflow", "")),
            )
        )
    return out


def _pr_changed_paths(gh_runner: GhRunner, pr: str) -> list[str]:
    data = _gh_json(gh_runner, ["pr", "view", pr, "--json", "files"])
    if not isinstance(data, dict):
        return []
    files = data.get("files") or []
    return [str(f.get("path", "")) for f in files if isinstance(f, dict) and f.get("path")]


def _run_attempts(gh_runner: GhRunner, run_ids: Iterable[str]) -> dict[str, int]:
    """Map each run id → its current GitHub attempt (default 1). The per-run
    one-rerun bound: a run at attempt > 1 has already been reran."""
    attempts: dict[str, int] = {}
    for rid in {r for r in run_ids if r}:
        data = _gh_json(gh_runner, ["run", "view", rid, "--json", "attempt"])
        if isinstance(data, dict):
            try:
                attempts[rid] = int(data.get("attempt", 1))
            except (TypeError, ValueError):
                attempts[rid] = 1
        else:
            attempts[rid] = 1
    return attempts


# ---------------------------------------------------------------------------
# Operator-authority guard (ADR-005)
# ---------------------------------------------------------------------------


def _operator_decided_dispatch_ids() -> set[str] | None:
    """Dispatch ids whose PR the operator has explicitly confirmed/denied
    (unconsumed ``PR`` chat-actions). Reconcile must NOT pre-empt a merge/close
    the operator owns. Returns ``None`` if the lookup itself failed → the caller
    fails CLOSED (defers every merge this pass) rather than risk overriding a veto."""
    try:
        from sibyl.chat_ops.actions import ChatActions

        ids: set[str] = set()
        for a in ChatActions().consumable(kinds=["PR"]):  # confirmed|denied, unconsumed
            did = (a.payload or {}).get("dispatch_id")
            if did is not None:
                ids.add(str(did))
        return ids
    except Exception:  # noqa: BLE001 — fail-closed: caller treats None as "block all merges"
        logger.warning(
            "reconcile: operator-decision lookup failed; deferring merges", exc_info=True
        )
        return None


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _candidate_tasks(queue: DispatchQueue) -> list[DispatchTask]:
    """Tasks that opened a PR which may still need reconciling.

    A task is a candidate iff it recorded a ``pr_url``, did *not* already
    auto-merge (``merge_action == 'merged'``), is *not* flagged terminal (its PR
    was found MERGED/CLOSED on a prior pass), and is recent (within
    ``RECONCILE_WINDOW_HOURS`` — an old PR still red is stuck/abandoned, not a
    flake to keep re-running). The live OPEN filter in
    :func:`reconcile_open_prs` does the authoritative pruning; the terminal flag
    just stops us re-fetching a PR that merged out-of-band (via the inline path
    or operator ✅) every pass for the rest of the window."""
    cutoff = datetime.now(UTC) - timedelta(hours=RECONCILE_WINDOW_HOURS)
    tasks = queue.list_tasks(limit=max(RECONCILE_MAX_PRS * 4, 40))
    out: list[DispatchTask] = []
    for t in tasks:
        if not t.pr_url:
            continue
        outcome = t.outcome or {}
        if outcome.get("merge_action") == "merged":
            continue
        if (outcome.get("reconcile") or {}).get("terminal"):
            continue
        if t.created_at is not None and t.created_at < cutoff:
            continue
        out.append(t)
        if len(out) >= RECONCILE_MAX_PRS:
            break
    return out


def _pr_ref(task: DispatchTask) -> str | None:
    """The numeric PR ref from the stored ``pr_url``. We deliberately do NOT
    fall back to a branch name — a stale/ambiguous branch could resolve
    ``gh pr merge`` against the wrong PR. No number → not actionable."""
    m = re.search(r"/pull/(\d+)", task.pr_url or "")
    return m.group(1) if m else None


def reconcile_open_prs(
    *,
    queue: DispatchQueue | None = None,
    gh_runner: GhRunner | None = None,
    automerge_enabled: bool | None = None,
    operator_decided: set[str] | None = None,
) -> dict[str, int]:
    """Scan the worker's own open PRs and reconcile each. Returns counts per
    action. Fail-soft: any per-PR error is logged and skipped; never raises.

    Single-flight via a Postgres advisory lock so concurrent supervisor workers
    don't double-act on the same PRs. ``operator_decided`` is injectable for
    tests; in production it is looked up once per pass."""
    if not RECONCILE_ENABLED:
        return {"disabled": 1}
    queue = queue or DispatchQueue()
    gh_runner = gh_runner or _default_gh_runner()
    if automerge_enabled is None:
        from sibyl.dispatch.worker import AUTOMERGE_ENABLED

        automerge_enabled = AUTOMERGE_ENABLED

    with _advisory_lock(queue) as got_lock:
        if not got_lock:
            logger.info("reconcile: another pass holds the lock — skipping")
            return {"locked_out": 1}
        # Look up operator-decided PRs once per pass (None ⇒ lookup failed ⇒
        # block all merges this pass).
        decided = (
            operator_decided if operator_decided is not None else _operator_decided_dispatch_ids()
        )
        return _run_pass(queue, gh_runner, automerge_enabled, decided)


def _run_pass(
    queue: DispatchQueue,
    gh_runner: GhRunner,
    automerge_enabled: bool,
    operator_decided: set[str] | None,
) -> dict[str, int]:
    counts = {RERUN: 0, MERGE: 0, ESCALATE: 0, WAIT: 0, NOOP: 0, "skipped": 0, "errors": 0}
    for task in _candidate_tasks(queue):
        pr = _pr_ref(task)
        if not pr:
            counts["skipped"] += 1
            continue
        try:
            action = _reconcile_one(queue, task, pr, gh_runner, automerge_enabled, operator_decided)
            counts[action] = counts.get(action, 0) + 1
        except Exception:  # noqa: BLE001 — one bad PR must not stall the rest
            counts["errors"] += 1
            logger.warning(
                "reconcile: dispatch %d (PR %s) raised", task.dispatch_id, pr, exc_info=True
            )
    logger.info("reconcile pass: %s", {k: v for k, v in counts.items() if v})
    return counts


def _reconcile_one(
    queue: DispatchQueue,
    task: DispatchTask,
    pr: str,
    gh_runner: GhRunner,
    automerge_enabled: bool,
    operator_decided: set[str] | None,
) -> str:
    state = _pr_state(gh_runner, pr)
    if state in ("MERGED", "CLOSED"):
        # Definitively terminal (merged via the inline path / operator ✅, or
        # closed) → flag it so it drops out of the candidate set instead of
        # being re-fetched every pass for the rest of the 72h window.
        _mark_terminal(queue, task, state)
        return "skipped"
    if state != "OPEN":
        # Unknown / None (transient gh error) → leave a candidate, retry next tick.
        return "skipped"

    checks = _pr_checks(gh_runner, pr)
    if checks is None:
        logger.info("reconcile: PR %s — checks not fetchable this tick; skipping", pr)
        return "skipped"

    changed = _pr_changed_paths(gh_runner, pr)
    safe = automerge.classify_diff(changed) == automerge.SAFE
    failing_run_ids = [c.run_id for c in checks if c.is_fail and c.run_id]
    run_attempts = _run_attempts(gh_runner, failing_run_ids) if failing_run_ids else {}

    decision = decide(
        checks,
        changed,
        safe=safe,
        automerge_enabled=automerge_enabled,
        run_attempts=run_attempts,
    )
    logger.info(
        "reconcile: PR %s (dispatch %d) → %s (%s)",
        pr,
        task.dispatch_id,
        decision.action,
        decision.detail,
    )

    if decision.action == RERUN:
        reran = []
        for rid in decision.rerun_run_ids:
            rc, _out, err = gh_runner(["run", "rerun", rid, "--failed"])
            if rc == 0:
                reran.append(rid)
            else:
                logger.warning("reconcile: rerun of run %s failed: %s", rid, err[:200])
        _journal(queue, task, action=RERUN, decision=decision, extra={"reran_runs": reran})
        return RERUN

    if decision.action == MERGE:
        # ADR-005: never pre-empt a merge/close the operator already decided.
        # operator_decided is None when the lookup failed → fail closed.
        if operator_decided is None or str(task.dispatch_id) in operator_decided:
            logger.info("reconcile: PR %s deferred — operator decision pending/failed-lookup", pr)
            return "skipped"
        rc, out, err = gh_runner(["pr", "merge", pr, "--squash"])
        if rc != 0:
            _journal(
                queue,
                task,
                action="merge_error",
                decision=decision,
                extra={"err": (err or out)[:200]},
            )
            return "errors"
        logger.info("reconcile: squash-merged PR %s (dispatch %d)", pr, task.dispatch_id)
        # Record merge_action='merged' so the task drops out of the candidate
        # set immediately (not re-scanned for the rest of the window).
        _journal(queue, task, action=MERGE, decision=decision, set_merged=True)
        return MERGE

    if decision.action == ESCALATE:
        _journal(queue, task, action=ESCALATE, decision=decision)
        return ESCALATE

    # WAIT / NOOP: nothing to do; don't journal churn every 2-min tick.
    return decision.action


def _journal(
    queue: DispatchQueue,
    task: DispatchTask,
    *,
    action: str,
    decision: ReconcileDecision,
    extra: dict | None = None,
    set_merged: bool = False,
) -> None:
    """Record what reconcile did into ``dispatch_tasks.outcome.reconcile`` for
    observability (and bump a soft rerun counter). Best-effort."""
    prior = (task.outcome or {}).get("reconcile") or {}
    reruns = int(prior.get("reruns", 0)) + (1 if action == RERUN else 0)
    patch: dict = {
        "reconcile": {
            "reruns": reruns,
            "last_action": action,
            "last_detail": decision.detail,
            "verdicts": decision.verdicts,
            **(extra or {}),
        }
    }
    if set_merged:
        patch["merge_action"] = "merged"
    try:
        queue.merge_outcome(task.dispatch_id, patch)
    except Exception:  # noqa: BLE001
        logger.warning("reconcile: could not journal dispatch %d", task.dispatch_id, exc_info=True)


def _mark_terminal(queue: DispatchQueue, task: DispatchTask, state: str) -> None:
    """Flag a task whose PR is now MERGED/CLOSED so :func:`_candidate_tasks`
    stops re-fetching it every pass. Preserves any prior reconcile fields."""
    prior = (task.outcome or {}).get("reconcile") or {}
    patch = {"reconcile": {**prior, "terminal": True, "last_state": state}}
    try:
        queue.merge_outcome(task.dispatch_id, patch)
    except Exception:  # noqa: BLE001
        logger.warning(
            "reconcile: could not mark dispatch %d terminal", task.dispatch_id, exc_info=True
        )


class _advisory_lock:
    """Context manager: ``pg_try_advisory_lock`` held for the reconcile pass on
    a dedicated pooled connection, explicitly released before the connection
    returns to the pool. ``__enter__`` yields whether the lock was acquired."""

    def __init__(self, queue: DispatchQueue) -> None:
        self._queue = queue
        self._conn_ctx: Any = None
        self._conn: Any = None
        self._got = False

    def __enter__(self) -> bool:
        try:
            self._conn_ctx = self._queue._db.get_connection()
            self._conn = self._conn_ctx.__enter__()
            with self._conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (_ADVISORY_LOCK_KEY,))
                self._got = bool(cur.fetchone()[0])
        except Exception:  # noqa: BLE001 — if locking infra is unavailable, run anyway (best-effort)
            logger.warning(
                "reconcile: advisory lock unavailable; proceeding unlocked", exc_info=True
            )
            self._got = True
        return self._got

    def __exit__(self, *exc: object) -> None:
        try:
            if self._conn is not None and self._got:
                with self._conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_ADVISORY_LOCK_KEY,))
        except Exception:  # noqa: BLE001
            logger.warning("reconcile: advisory unlock failed", exc_info=True)
        finally:
            if self._conn_ctx is not None:
                self._conn_ctx.__exit__(*exc)


def _default_gh_runner() -> GhRunner:
    """Default subprocess-backed gh runner (reconcile runs from the repo root)."""
    import subprocess

    def _run(args: list[str]) -> tuple[int, str, str]:
        proc = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=120, check=False
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    return _run
