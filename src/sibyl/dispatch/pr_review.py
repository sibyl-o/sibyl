"""In-loop adversarial pre-review for the autonomous dev loop.

Every PR the dispatch worker opens gets an automatic expert-panel review
posted as a PR comment *before a human looks at it*. This is the stated
precondition for ever re-expanding the automerge allowlist: PR #1738
calibrated the allowlist DOWN after 4 of 4 bot PRs — including a test-only
PR that classified SAFE — needed panel-found fixes. A cheap, always-on
review comment surfaces those findings up front.

Design
------
:func:`review_pr` is a pure-ish orchestrator: BOTH the panel call and the
gh call are injected, so unit tests run entirely offline (mirrors how
:func:`sibyl.dispatch.automerge.maybe_automerge` takes ``gh_runner`` and
how :class:`sibyl.optim.mutator.ReflectiveMutator` injects its ``llm_fn``).

* ``panel_fn`` — the review-panel seam. The worker wires in
  :func:`default_panel_fn`, which shells out to ``claude --print`` via the
  shared :func:`sibyl.learning.claude_print_invoker.call_llm` contract
  (Max-plan subscription, ANTHROPIC_API_KEY stripped, Ollama fallback) —
  the established headless-LLM invocation pattern in this repo, the same
  one :mod:`sibyl.learning.kill_switch_investigator` and
  :mod:`sibyl.event_dispatch` use. There is no in-process expert-panel MCP
  server to call, so ``claude --print`` *is* the panel here.
* ``gh_runner`` — the same ``(rc, stdout, stderr)`` closure shape
  ``maybe_automerge`` uses. The comment is posted with
  ``gh pr comment <url> --body-file <tmp>`` — NEVER an inline ``--body``:
  a review is full of backticks/fences that a shell would mangle into
  command substitution (repo rule).

Parsing contract (NOT wired into automerge here — that is a later task):
the review prompt demands a per-finding severity tag and an explicit
verdict line, and the posted comment ends with a machine-greppable marker
on its own line, e.g. ``<!-- review: critical=0 high=1 medium=3 low=2 -->``.
A future automerge gate can grep that marker to block on CRITICAL/HIGH
counts.

Everything here is advisory and fail-soft: :func:`review_pr` never raises
(a panel outage, an oversized diff, or a gh failure all resolve to
``posted=False`` with a reason in ``detail``), and the worker wraps the
whole step in try/except so a review hiccup can never flip a delivered
task to failed.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field

from sibyl.dispatch.automerge import GhRunner

logger = logging.getLogger(__name__)

# The review panel seam: prompt in, raw review markdown out. Injected so
# unit tests run offline; the worker wires :func:`default_panel_fn`.
PanelFn = Callable[[str], str]

# Skip review above this many diff lines (cost cap). Overridable per-call;
# the worker reads ``SIBYL_AUTODEV_PR_REVIEW_MAX_LINES`` and passes it in.
DEFAULT_MAX_DIFF_LINES = 2000

# Severity buckets, most-severe first. The marker + ``severities`` dict use
# these lowercase keys; the prompt asks the panel for the uppercase tags.
_SEVERITIES = ("critical", "high", "medium", "low")

# Bracketed severity tags like ``[HIGH]`` — deliberately narrow so prose
# ("this is not a critical issue") does not inflate the count. The prompt
# mandates this exact shape per finding.
_SEVERITY_RE = re.compile(r"\[(critical|high|medium|low)\]", re.IGNORECASE)

# Prompt template — a module-level constant so it is greppable/tunable in
# one place (mirrors the GEPA-targetable templates in
# kill_switch_investigator). Rendered via ``.format(diff_text=...)``; the
# ONLY placeholder is ``{diff_text}`` and braces inside the substituted
# diff are safe because ``.format`` parses only the template string.
REVIEW_PROMPT_TEMPLATE = """\
You are a skeptical expert code-review panel examining a pull request that was
written by an autonomous dev agent, BEFORE any human looks at it. These diffs
have historically shipped subtle bugs even when they looked trivially safe (a
recent test-only PR still needed fixes), so do not rubber-stamp — actively hunt
for problems.

Review the unified diff below for: correctness bugs, security issues, broken or
unstated contracts, missing/insufficient tests, and violations of the
repository's conventions. Judge only what the diff actually changes.

# Diff under review

```diff
{diff_text}
```

# How to respond

List each finding on its OWN line, starting with a severity tag in square
brackets — one of [CRITICAL], [HIGH], [MEDIUM], or [LOW] — then the location
and a one-line explanation:

    [HIGH] path/to/file.py:42 - unchecked None deref when the cache misses

Order findings most-severe first. If you genuinely find nothing wrong, say so
in one line and list no findings.

Finish with EXACTLY ONE verdict line, on its own line, in this form:

    VERDICT: APPROVE|REQUEST_CHANGES|COMMENT - one-sentence summary

Use REQUEST_CHANGES if any finding is [CRITICAL] or [HIGH]. Be concise.
"""


@dataclass
class ReviewResult:
    """Outcome of one :func:`review_pr` call.

    ``posted`` is True only when the comment actually reached GitHub.
    ``severities`` maps each of critical/high/medium/low to its count (empty
    when the review was skipped or the panel failed). ``detail`` always
    carries a human-readable reason — the skip cause, the panel/gh error, or
    a success note.
    """

    posted: bool
    finding_count: int
    severities: dict[str, int] = field(default_factory=dict)
    detail: str = ""


def default_panel_fn(prompt: str) -> str:
    """Default review panel: headless ``claude --print`` with Ollama fallback.

    Routes through :func:`sibyl.learning.claude_print_invoker.call_llm`, the
    shared contract that strips ``ANTHROPIC_API_KEY`` (so the call bills the
    operator's Max-plan subscription, not the API) and falls back to local
    Ollama if claude is unreachable. This IS the established headless-LLM
    invocation pattern in this repo.

    Raises ``RuntimeError`` if BOTH providers fail, so :func:`review_pr`
    records ``posted=False`` rather than posting an empty review.
    """
    from sibyl.learning.claude_print_invoker import call_llm

    text, provider = call_llm(prompt)
    if text is None:
        raise RuntimeError("review panel LLM unavailable (claude + ollama both failed)")
    logger.debug("pr_review: panel review produced by provider=%s", provider)
    return text


def _count_severities(review_text: str) -> dict[str, int]:
    """Count bracketed ``[SEVERITY]`` tags in the panel's review."""
    counts = {sev: 0 for sev in _SEVERITIES}
    for match in _SEVERITY_RE.finditer(review_text):
        counts[match.group(1).lower()] += 1
    return counts


def _severity_marker(severities: dict[str, int]) -> str:
    """Machine-greppable trailing marker: ``<!-- review: critical=.. -->``.

    On its own line so a future automerge gate can grep the CRITICAL/HIGH
    counts without parsing prose.
    """
    parts = " ".join(f"{sev}={severities.get(sev, 0)}" for sev in _SEVERITIES)
    return f"<!-- review: {parts} -->"


def _build_comment(review_text: str, severities: dict[str, int]) -> str:
    """Assemble the PR comment: header + panel review + severity marker."""
    return (
        "## 🤖 Automated pre-review\n\n"
        "An expert panel reviewed this autodev PR before human review. "
        "**Advisory only — this is not a merge gate.**\n\n"
        f"{review_text.strip()}\n\n"
        "---\n"
        f"{_severity_marker(severities)}\n"
    )


def _post_comment(pr_url: str, body: str, gh_runner: GhRunner) -> tuple[bool, str]:
    """Post ``body`` as a PR comment via ``gh pr comment --body-file``.

    A body-file is mandatory (never inline ``--body``): the review is full of
    backticks/fences a shell would turn into command substitution. Returns
    ``(posted, detail)`` and never raises — a gh failure or a gh_runner that
    itself raises both resolve to ``(False, <reason>)``.
    """
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", prefix="pr-review-", delete=False, encoding="utf-8"
        ) as tmp:
            tmp.write(body)
            tmp_path = tmp.name
    except OSError as exc:
        return False, f"tempfile error: {exc}"
    try:
        rc, out, err = gh_runner(["pr", "comment", pr_url, "--body-file", tmp_path])
    except Exception as exc:  # noqa: BLE001 — gh is best-effort; never raise
        return False, f"gh error: {type(exc).__name__}: {exc}"
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            logger.debug("pr_review: could not remove temp body file %s", tmp_path)
    if rc != 0:
        return False, f"gh pr comment rc={rc}: {(err or out)[:200].strip()}"
    return True, "review comment posted"


def review_pr(
    pr_url: str,
    diff_text: str,
    *,
    panel_fn: PanelFn,
    gh_runner: GhRunner,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
) -> ReviewResult:
    """Run an expert-panel review of ``diff_text`` and post it on ``pr_url``.

    Flow: cost-cap the diff → build the review prompt → call the (injected)
    panel → count severities → post the comment via the (injected) gh runner.

    Never raises: an oversized diff, a panel that errors/returns empty, and a
    gh failure all resolve to ``posted=False`` with the reason in
    ``ReviewResult.detail`` — the caller (the worker) treats this as advisory
    and fail-soft.
    """
    n_lines = len(diff_text.splitlines())
    if n_lines > max_diff_lines:
        detail = f"skipped: diff too large ({n_lines} lines > {max_diff_lines} max)"
        logger.info("pr_review: %s for %s", detail, pr_url)
        return ReviewResult(posted=False, finding_count=0, detail=detail)

    prompt = REVIEW_PROMPT_TEMPLATE.format(diff_text=diff_text)
    try:
        review_text = panel_fn(prompt)
    except Exception as exc:  # noqa: BLE001 — panel is best-effort; never raise
        detail = f"panel error: {type(exc).__name__}: {exc}"
        logger.warning("pr_review: %s for %s", detail, pr_url, exc_info=True)
        return ReviewResult(posted=False, finding_count=0, detail=detail)

    if not review_text or not review_text.strip():
        detail = "panel returned an empty review"
        logger.warning("pr_review: %s for %s", detail, pr_url)
        return ReviewResult(posted=False, finding_count=0, detail=detail)

    severities = _count_severities(review_text)
    finding_count = sum(severities.values())
    body = _build_comment(review_text, severities)

    posted, post_detail = _post_comment(pr_url, body, gh_runner)
    return ReviewResult(
        posted=posted,
        finding_count=finding_count,
        severities=severities,
        detail=post_detail,
    )


__all__ = [
    "DEFAULT_MAX_DIFF_LINES",
    "PanelFn",
    "REVIEW_PROMPT_TEMPLATE",
    "ReviewResult",
    "default_panel_fn",
    "review_pr",
]
