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
from enum import StrEnum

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

# Severity tags, counted ONLY at the start of a line (the shape the prompt
# mandates for a finding). Panel review of this module (PR #1739, unanimous
# 7/7) killed the original unanchored regex: it counted any bracketed token
# anywhere in the prose, so "I found no [CRITICAL] or [HIGH] issues" scored
# critical=1 high=1, and a panel that echoed the prompt's own example line
# minted a phantom finding. Both directions corrupt the marker that a future
# merge gate is meant to trust.
_SEVERITY_RE = re.compile(r"^\s*\[(critical|high|medium|low)\]", re.IGNORECASE | re.MULTILINE)

# Fenced code blocks are stripped before counting: a review that quotes the
# diff (or its own example) must not mint findings.
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)

# HTML comments are stripped from the panel's text before it is embedded in
# the comment body. The reviewed agent authors the diff, the diff reaches the
# reviewer's prompt, and the reviewer's output lands next to the trusted
# marker — a two-hop channel into the exact string a gate parses. Nothing the
# panel emits may look like a marker.
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

# Verdict line: mandated by the prompt, and now actually parsed. An
# unparseable or count-inconsistent verdict is NOT a pass.
_VERDICT_RE = re.compile(r"^\s*VERDICT:\s*(APPROVE|REQUEST_CHANGES|COMMENT)\b", re.MULTILINE)

# Explicit "I looked and found nothing" token. Absence of tags alone must not
# read as a clean review — a truncated or lazy reply has the same shape.
_NO_FINDINGS_TOKEN = "NO_FINDINGS"

# Marker schema version. Bump when the marker's fields change so a future
# gate can refuse to trust markers written by an older, advisory-era build.
MARKER_SCHEMA = 2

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

Your severity tags are COUNTED BY A MACHINE and will drive merge policy. A tag
is only counted when it is the FIRST thing on its line. An issue you describe
in prose without a line-leading tag is invisible to that policy — so tag every
issue you actually believe in, and do not use bracketed severity words in your
narrative.

List each finding on its OWN line, starting with a severity tag in square
brackets — one of [CRITICAL], [HIGH], [MEDIUM], or [LOW] — then the location
and a one-line explanation, like this (this example is illustrative; do not
echo it back):

    [SEVERITY] path/to/file.py:42 - one-line explanation

If you are unsure whether something is a real defect, tag it rather than
omitting it, and do not APPROVE.

Order findings most-severe first. If you genuinely reviewed the diff and found
nothing wrong, write the single token NO_FINDINGS on its own line and list no
findings. (Silence is not the same as a clean review, and is not treated as
one.)

Finish with EXACTLY ONE verdict line, on its own line, in this form:

    VERDICT: APPROVE|REQUEST_CHANGES|COMMENT - one-sentence summary

Use REQUEST_CHANGES if any finding is [CRITICAL] or [HIGH]. Be concise.
"""


class ReviewStatus(StrEnum):
    """Why this review ended the way it did.

    A boolean ``posted`` collapsed five distinct outcomes into two shapes, so
    "the panel died" was indistinguishable from "the panel found nothing" —
    the exact silent under-reporting this step exists to prevent (PR #1739
    panel, 6/7 legs). Only :data:`ReviewStatus.POSTED` is a real attestation;
    a future merge gate MUST treat every other status as non-passing.
    """

    POSTED = "posted"
    SKIPPED_TOO_LARGE = "skipped_too_large"
    PANEL_FAILED = "panel_failed"
    EMPTY = "empty"
    POST_FAILED = "post_failed"


# The only status a merge gate may ever read as "reviewed". Exported so the
# gate imports the invariant instead of re-deriving it.
PASSING_STATUSES = frozenset({ReviewStatus.POSTED})


@dataclass
class ReviewResult:
    """Outcome of one :func:`review_pr` call.

    ``status`` is authoritative; ``posted`` is kept as a convenience mirror of
    ``status is POSTED``. ``severities`` is ALWAYS zero-filled (never ``{}``)
    so consumers get one stable shape. ``verdict`` is the panel's parsed
    verdict line, or None when absent/unparseable — and an absent verdict is
    not a pass. ``detail`` carries the human-readable reason.

    Note ``POST_FAILED`` retains the real counts and verdict: the review
    succeeded and found things; only publication failed. That distinction is
    why the status enum exists.
    """

    posted: bool
    finding_count: int
    severities: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_SEVERITIES, 0))
    detail: str = ""
    status: ReviewStatus = ReviewStatus.POSTED
    verdict: str | None = None
    provider: str | None = None
    consistent: bool = True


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


def _strip_uncountable(review_text: str) -> str:
    """Remove fenced code blocks before counting.

    A review that quotes the diff — or echoes the prompt's own example line —
    must not mint findings out of quoted text.
    """
    return _FENCE_RE.sub("", review_text)


def _count_severities(review_text: str) -> dict[str, int]:
    """Count line-leading ``[SEVERITY]`` tags outside fenced code blocks."""
    counts = dict.fromkeys(_SEVERITIES, 0)
    for match in _SEVERITY_RE.finditer(_strip_uncountable(review_text)):
        counts[match.group(1).lower()] += 1
    return counts


def _parse_verdict(review_text: str) -> str | None:
    """The panel's ``VERDICT:`` value, or None if absent/ambiguous.

    Exactly one verdict line is required. Zero (the panel ignored the format)
    and more than one (which one governs?) are both unparseable — and an
    unparseable verdict must never read as approval.
    """
    matches: list[str] = _VERDICT_RE.findall(_strip_uncountable(review_text))
    if len(matches) != 1:
        return None
    return str(matches[0]).upper()


def _is_consistent(verdict: str | None, severities: dict[str, int], review_text: str) -> bool:
    """Do the verdict, the counts, and the no-findings token agree?

    Inconsistency means the machine-readable summary cannot be trusted to
    represent the review, so the gate must not pass on it. Cases:

    * REQUEST_CHANGES with zero CRITICAL/HIGH — the panel rejected the PR but
      its tags say clean (the format-drift path: a scathing narrative whose
      tags a gate would happily merge over).
    * APPROVE while CRITICAL/HIGH tags exist — self-contradiction.
    * APPROVE with no findings AND no explicit NO_FINDINGS token — silence
      dressed as a clean review.
    * No parseable verdict at all.
    """
    if verdict is None:
        return False
    blocking = severities.get("critical", 0) + severities.get("high", 0)
    if verdict == "REQUEST_CHANGES" and blocking == 0:
        return False
    if verdict == "APPROVE" and blocking > 0:
        return False
    if verdict == "APPROVE" and sum(severities.values()) == 0:
        return _NO_FINDINGS_TOKEN in _strip_uncountable(review_text)
    return True


def _severity_marker(
    severities: dict[str, int],
    *,
    status: ReviewStatus,
    verdict: str | None,
    consistent: bool,
    head_sha: str | None,
    provider: str | None,
) -> str:
    """Machine-greppable trailing marker, on its own line.

    Carries far more than counts, because counts alone are not an
    attestation (PR #1739 panel): ``status`` says whether a review actually
    happened, ``sha`` binds it to the reviewed commit so a stale clean marker
    cannot vouch for later pushes, ``consistent`` reports whether the verdict
    and the counts agree, ``provider`` records WHICH model spoke (the Ollama
    fallback is the least trustworthy reviewer and must be visible), and
    ``v`` lets a future gate refuse advisory-era markers outright.
    """
    parts = [
        f"v={MARKER_SCHEMA}",
        f"status={status.value}",
        f"verdict={(verdict or 'unparseable').lower()}",
        f"consistent={'1' if consistent else '0'}",
        f"sha={head_sha or 'unknown'}",
        f"provider={provider or 'unknown'}",
        *(f"{sev}={severities.get(sev, 0)}" for sev in _SEVERITIES),
    ]
    return f"<!-- review: {' '.join(parts)} -->"


def _build_comment(
    review_text: str,
    severities: dict[str, int],
    *,
    status: ReviewStatus,
    verdict: str | None,
    consistent: bool,
    head_sha: str | None,
    provider: str | None,
) -> str:
    """Assemble the PR comment: header + panel text + attestation marker.

    ``review_text`` is UNTRUSTED — it is downstream of a diff the reviewed
    agent authored — so HTML comments are stripped from it before embedding.
    Otherwise a review could carry its own ``<!-- review: ... -->`` and forge
    the field a gate parses.
    """
    safe_text = _HTML_COMMENT_RE.sub("", review_text).strip()
    banner = (
        "One automated reviewer (a single LLM call, not a multi-provider panel) "
        "read this autodev PR before human review. **Advisory only — not a merge "
        "gate today.** The trailing marker is a machine-readable attestation; a "
        "future gate may consume it, so treat its accuracy as load-bearing."
    )
    warn = (
        ""
        if consistent
        else (
            "\n> ⚠️ **Inconsistent review**: the verdict and the severity tags disagree, "
            "or the verdict was unparseable. This attestation is NOT a pass.\n"
        )
    )
    marker = _severity_marker(
        severities,
        status=status,
        verdict=verdict,
        consistent=consistent,
        head_sha=head_sha,
        provider=provider,
    )
    return f"## 🤖 Automated pre-review\n\n{banner}\n{warn}\n{safe_text}\n\n---\n{marker}\n"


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
    head_sha: str | None = None,
) -> ReviewResult:
    """Run a review of ``diff_text`` and post it as a comment on ``pr_url``.

    Flow: cost-cap → prompt → (injected) panel → count + parse verdict →
    consistency check → post via the (injected) gh runner.

    Never raises. Every outcome carries a :class:`ReviewStatus`; only
    ``POSTED`` is an attestation. A skip or a panel failure still posts a
    VISIBLE comment carrying a non-passing marker — silence would be
    indistinguishable from a clean review, and the diffs that trip the size
    cap are the ones most likely to hide bugs.
    """
    zero = dict.fromkeys(_SEVERITIES, 0)

    def _degraded(status: ReviewStatus, detail: str) -> ReviewResult:
        """Post a visible non-passing artifact, then report the status.

        The comment is best-effort: if it cannot be posted the status still
        reports what happened, so the caller never mistakes this for a pass.
        """
        body = _build_comment(
            f"_No review was produced: {detail}._",
            zero,
            status=status,
            verdict=None,
            consistent=False,
            head_sha=head_sha,
            provider=None,
        )
        _post_comment(pr_url, body, gh_runner)
        return ReviewResult(
            posted=False,
            finding_count=0,
            severities=dict(zero),
            detail=detail,
            status=status,
            verdict=None,
            consistent=False,
        )

    n_lines = len(diff_text.splitlines())
    if n_lines > max_diff_lines:
        detail = f"skipped: diff too large ({n_lines} lines > {max_diff_lines} max)"
        logger.warning("pr_review: %s for %s", detail, pr_url)
        return _degraded(ReviewStatus.SKIPPED_TOO_LARGE, detail)

    prompt = REVIEW_PROMPT_TEMPLATE.format(diff_text=diff_text)
    provider: str | None = None
    try:
        panel_out = panel_fn(prompt)
    except Exception as exc:  # noqa: BLE001 — panel is best-effort; never raise
        detail = f"panel error: {type(exc).__name__}: {exc}"
        logger.warning("pr_review: %s for %s", detail, pr_url, exc_info=True)
        return _degraded(ReviewStatus.PANEL_FAILED, detail)

    # A panel may return (text, provider) or bare text. Anything else is a
    # broken seam — treat it as a failure rather than letting .strip() raise
    # outside the guarded call.
    if isinstance(panel_out, tuple) and len(panel_out) == 2:
        panel_out, provider = panel_out
    if not isinstance(panel_out, str) or not panel_out.strip():
        detail = f"panel returned an unusable review ({type(panel_out).__name__})"
        logger.warning("pr_review: %s for %s", detail, pr_url)
        return _degraded(ReviewStatus.EMPTY, detail)

    review_text = panel_out
    severities = _count_severities(review_text)
    finding_count = sum(severities.values())
    verdict = _parse_verdict(review_text)
    consistent = _is_consistent(verdict, severities, review_text)
    if not consistent:
        logger.warning(
            "pr_review: %s verdict/severity mismatch (verdict=%s severities=%s)",
            pr_url,
            verdict,
            severities,
        )

    body = _build_comment(
        review_text,
        severities,
        status=ReviewStatus.POSTED,
        verdict=verdict,
        consistent=consistent,
        head_sha=head_sha,
        provider=provider,
    )
    posted, post_detail = _post_comment(pr_url, body, gh_runner)
    # A post failure keeps the real counts — the review DID happen and found
    # things; only publication failed. Collapsing this to zeros would discard
    # the very findings the step exists to surface.
    return ReviewResult(
        posted=posted,
        finding_count=finding_count,
        severities=severities,
        detail=post_detail,
        status=ReviewStatus.POSTED if posted else ReviewStatus.POST_FAILED,
        verdict=verdict,
        provider=provider,
        consistent=consistent,
    )


__all__ = [
    "DEFAULT_MAX_DIFF_LINES",
    "PanelFn",
    "REVIEW_PROMPT_TEMPLATE",
    "ReviewResult",
    "default_panel_fn",
    "review_pr",
]
