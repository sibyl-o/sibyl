"""Path-classifier + conditional auto-merge for the autonomous dev loop.

The operator opted into "auto-merge only when full CI is green AND the
diff touches *safe* paths; everything else stays a draft PR for human
review." This module is that gate.

Safety rationale: Sibyl trades real (if small) capital under an
ADR/gate culture, so this gate is conservative and default-deny.

**Corrected 2026-08-23 (B-5).** This docstring previously justified that
conservatism with "the repo has **no GitHub-side branch protection** on the
free tier (TODOS.md §C8 waiver). So this classifier + the CI-green check
*is* the merge gate." **That premise died on 2026-07-24 and this comment
went stale for a month.** `TODOS.md` records the disposition accurately —
"ADR-006 §C8 waiver — v1.1 revisit (2026-07-24): **WAIVER STRUCK**", the
repo moved `raold/sibyl` → `sibyl-o/sibyl` on GitHub Enterprise and branch
protection was enabled — but this docstring, which *cites* that waiver, was
never updated with it. The doc moved; its dependent citation did not.

``main`` now carries branch protection with six required
contexts — ``lint``, ``typecheck``, ``config-validate``, ``ocaml``,
``test (domains, …)``, ``test (non-domains, …)``. Re-verify rather than
trust this sentence::

    gh api repos/sibyl-o/sibyl/branches/main/protection \
      --jq '.required_status_checks.contexts'

The conclusion is unchanged, but it now rests on the right argument. This
classifier is a **second** gate, not the only one — and it stays
conservative because *CI-green is not sufficient evidence of correctness*,
which here is a measured fact rather than a worry: the autodev loop's first
four PRs were reviewed by a 7-model panel and **4 of 4 needed substantive
fixes**, and #1718 shipped through a SAFE classification carrying a wrong
hand-rolled parser and an OOM narrative that inverted cgroup-v2 victim
selection. Branch protection cannot catch that class — it only enforces
that the required checks ran and passed. The hazard this module guards is
DURABLE FALSE ASSURANCE, and no required-context list addresses it.

``classify_diff`` is pure (unit-tested per path); ``maybe_automerge``
wraps the ``gh`` CLI behind an injectable runner so the decision logic
is testable without GitHub.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

logger = logging.getLogger(__name__)

SAFE = "safe"
NEEDS_HUMAN = "needs_human"

# Kill switch IN CODE, not only in unit env (2026-08-06). `maybe_automerge`
# still classifies — the shadow signal is how we learn whether any class is
# ever provably safe — but it never merges while this is True.
#
# Why in code as well as env: `SIBYL_AUTODEV_AUTOMERGE=1` is one drop-in away,
# and the panel review of this module (PR #1738) established that NO class in
# this repo is currently provable-inert. Markdown is agent instruction
# surface; docs/ carries CI gate inputs. A gate whose only remaining "safe"
# class is unproven should not be one env var from merging unreviewed bot
# diffs on a repo with no branch protection.
#
# Clear this ONLY together with an in-loop adversarial review step that gates
# the merge on its verdict (dispatch backlog), plus a stated re-expansion
# criterion — not because the loop feels slow.
AUTOMERGE_SUSPENDED = True

# Prefixes/suffixes that are auto-merge eligible:
#   - docs/**          documentation
#   - **/*.md          any markdown (READMEs, TODOS, ADR prose)
#
# CALIBRATED DOWN 2026-08-06 — `tests/**` and `scripts/check_*.py` were
# REMOVED from this allowlist on evidence, not theory.
#
# The original rationale ("nothing here can alter trading/runtime behavior")
# is true, but it measures the wrong hazard. The autodev loop's first four
# PRs were reviewed by a 7-model panel and **4 of 4 needed substantive
# fixes**. The decisive case is #1718, which touched exactly ONE file —
# `tests/unit/deploy/test_retrain_dl_experts_unit.py`, classified SAFE by
# this module — and shipped with a wrong hand-rolled suffix parser,
# presence-guards where the house rule requires pinned values, and an
# OOM-mechanics narrative that INVERTED cgroup-v2 victim selection. None of
# that can lose money directly. All of it can make a future reader (or
# model) believe a guard holds when it does not.
#
# That is the hazard test/lint paths actually carry: not blast radius but
# DURABLE FALSE ASSURANCE, in a system whose entire safety story is "tests
# and gates hold". A defective guard that auto-merges is indistinguishable
# from a working one until the day it was supposed to fire. The same
# argument retires `scripts/check_*.py` — lint guards are assurance code by
# definition.
#
# Docs stay eligible: a wrong sentence in a runbook is discoverable by the
# next reader and asserts nothing to the machine.
#
# Re-expanding needs NEW evidence — a run of bot PRs whose test changes
# survive adversarial review unamended, or an in-loop review step that
# catches these before the merge gate. Do not widen this because the
# classifier "feels too strict".
_SAFE_DIR_PREFIXES = ("docs/",)

# Paths that must NEVER auto-merge. These are now ENFORCED (deny-wins,
# checked before any allow rule) — until 2026-08-06 this tuple was defined
# and referenced nowhere, so it documented an invariant the module did not
# hold: `src/sibyl/risk/README.md` and `deploy/README.md` classified SAFE
# straight through the markdown rule.
_DANGER_PREFIXES = (
    "src/sibyl/trading/",
    "src/sibyl/risk/",
    "src/sibyl/execution/",
    "src/sibyl/markets/",
    "src/sibyl/exchanges/",
    "configs/",
    "deploy/",
    "alembic/",
    "ocaml/",
)

# Machine-read text that LOOKS like prose. Markdown in THIS repo is an
# instruction surface, not documentation: CLAUDE.md and .claude/rules/*.md
# load into every agent session, skills/*/SKILL.md are auto-discovered and
# executed, docs/adr/*.md carry decision gates, and docs/ holds two CI gate
# inputs (docs_coverage_baseline.json, api/portal_openapi.yaml). Letting the
# worker auto-merge these means letting it rewrite its own instructions.
# Deny-wins, same as _DANGER_PREFIXES.
_MACHINE_READ_PREFIXES = (
    ".claude/",
    ".github/",
    "skills/",
    "docs/adr/",
    # adjudication memos: machine-parsed decision blocks (verdict-shepherd spec §3.3/§3.5)
    "docs/adjudications/",
    "docs/api/",
    "docs/preregistration/",
    "docs/superpowers/",
)
_MACHINE_READ_FILES = ("CLAUDE.md", "AGENTS.md", "README.md")


@dataclass
class MergeDecision:
    action: str  # merged | left_as_draft | ci_failed | would_merge | error
    classification: str
    detail: str


def _path_is_safe(path: str) -> bool:
    p = PurePosixPath(path.strip().lstrip("./"))
    s = p.as_posix()
    if not s or ".." in p.parts:
        return False
    # DENY WINS, before any allow rule.
    if any(s.startswith(prefix) for prefix in _DANGER_PREFIXES):
        return False
    if any(s.startswith(prefix) for prefix in _MACHINE_READ_PREFIXES):
        return False
    if p.name in _MACHINE_READ_FILES:
        return False
    # Allow: markdown only, and only under the prose roots. `docs/**` is NOT
    # blanket-eligible — it carries JSON/YAML that CI gates read.
    if p.suffix != ".md":
        return False
    return any(s.startswith(prefix) for prefix in _SAFE_DIR_PREFIXES)


def classify_diff(changed_paths: Iterable[str]) -> str:
    """Return ``"safe"`` iff *every* changed path is auto-merge eligible.

    Empty input → ``"needs_human"`` (a PR with no detectable changed
    files is suspicious; never auto-merge it).
    """
    paths = [p for p in changed_paths if p and p.strip()]
    if not paths:
        return NEEDS_HUMAN
    return SAFE if all(_path_is_safe(p) for p in paths) else NEEDS_HUMAN


# A gh runner returns (returncode, stdout, stderr).
GhRunner = Callable[[list[str]], "tuple[int, str, str]"]


def _wait_for_ci(
    pr_ref: str,
    gh_runner: GhRunner,
    *,
    sleep_fn: Callable[[float], None],
    register_attempts: int = 12,
    register_sleep_s: float = 20.0,
) -> tuple[bool, str]:
    """Block on full CI, tolerating the registration race.

    ``gh pr checks --watch`` blocks until checks complete — BUT on a
    just-opened PR the checks often aren't registered yet, in which case
    gh prints "no checks reported" and returns immediately (non-zero).
    Taking that at face value falsely marks every fresh PR ``ci_failed``.
    So: if we see the no-checks signal, wait and retry until checks appear
    (bounded), then let ``--watch`` do its real blocking. Returns
    ``(green, detail)``.
    """
    for _ in range(register_attempts):
        rc, out, err = gh_runner(["pr", "checks", pr_ref, "--watch"])
        text = f"{out}\n{err}".lower()
        if "no check" in text:  # checks not registered yet → wait + retry
            sleep_fn(register_sleep_s)
            continue
        return rc == 0, f"gh pr checks rc={rc}"
    return False, "checks never registered within budget"


def maybe_automerge(
    pr_ref: str,
    changed_paths: Iterable[str],
    *,
    gh_runner: GhRunner,
    do_merge: bool = True,
    sleep_fn: Callable[[float], None] | None = None,
) -> MergeDecision:
    """Decide and (optionally) execute an auto-merge.

    Steps: classify → (if not safe, leave as draft) → block on full CI
    via :func:`_wait_for_ci` (``gh pr checks --watch`` + registration-race
    tolerance) → (if green) ``gh pr merge --squash``.

    ``do_merge=False`` stops after the CI check and reports
    ``"would_merge"`` (used for dry-run verification).

    SUSPENDED (2026-08-06): while :data:`AUTOMERGE_SUSPENDED` is set, this
    never merges — it classifies (so the shadow signal keeps accruing) and
    returns ``left_as_draft`` before touching ``gh``. See the constant.
    """
    sleep_fn = sleep_fn or time.sleep
    classification = classify_diff(changed_paths)
    if AUTOMERGE_SUSPENDED:
        logger.info(
            "pr %s classified %s — auto-merge SUSPENDED, leaving for human review",
            pr_ref,
            classification,
        )
        return MergeDecision(
            "left_as_draft", classification, "auto-merge suspended pending in-loop review"
        )
    if classification != SAFE:
        logger.info("pr %s classified needs_human — leaving as draft", pr_ref)
        return MergeDecision("left_as_draft", classification, "diff touches non-allowlisted paths")

    green, detail = _wait_for_ci(pr_ref, gh_runner, sleep_fn=sleep_fn)
    if not green:
        logger.warning("pr %s CI not green: %s", pr_ref, detail)
        return MergeDecision("ci_failed", classification, detail)

    if not do_merge:
        return MergeDecision("would_merge", classification, "CI green; merge suppressed (dry-run)")

    # No --delete-branch: GitHub auto-deletes the remote branch on merge
    # (delete_branch_on_merge is enabled), and from inside the PR's own
    # worktree the local-branch-delete step fails (the branch is checked
    # out there) → gh exits non-zero even though the merge succeeded →
    # false "error" + false ping. The worker cleans up the local
    # worktree/branch separately.
    rc, out, err = gh_runner(["pr", "merge", pr_ref, "--squash"])
    if rc != 0:
        return MergeDecision("error", classification, f"gh pr merge rc={rc}: {(err or out)[:200]}")
    logger.info("pr %s auto-merged (squash)", pr_ref)
    return MergeDecision("merged", classification, "squash-merged after green CI")
