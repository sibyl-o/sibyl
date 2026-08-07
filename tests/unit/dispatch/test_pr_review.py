"""Tests for :mod:`sibyl.dispatch.pr_review` — the in-loop pre-review step.

Both seams (the review panel and the gh CLI) are injected, so every test
runs fully offline: no real LLM, no real ``gh``. Covers the four branches
that matter — happy post, panel failure, oversized-diff skip, gh failure —
plus the severity-marker parsing contract.
"""

from __future__ import annotations

from pathlib import Path

from sibyl.dispatch import pr_review
from sibyl.dispatch.pr_review import ReviewResult, review_pr

# A canned panel review in the format the prompt mandates.
_CANNED_REVIEW = (
    "[CRITICAL] src/x.py:10 - off-by-one drops the last row\n"
    "[HIGH] src/y.py:5 - unchecked None deref on cache miss\n"
    "[MEDIUM] src/z.py:1 - shadowed builtin\n"
    "[MEDIUM] src/z.py:9 - magic number, extract a constant\n"
    "VERDICT: REQUEST_CHANGES - one critical and one high must be fixed\n"
)

_SMALL_DIFF = "diff --git a/x.py b/x.py\n@@ -1 +1 @@\n-old\n+new\n"


def _capturing_gh(rc: int = 0, stdout: str = "", stderr: str = ""):
    """A gh_runner that records its args and the body-file contents."""
    captured: dict = {"calls": []}

    def run(args: list[str]) -> tuple[int, str, str]:
        captured["calls"].append(args)
        captured["args"] = args
        if "--body-file" in args:
            body_path = args[args.index("--body-file") + 1]
            captured["body"] = Path(body_path).read_text()
        return rc, stdout, stderr

    run.captured = captured  # type: ignore[attr-defined]
    return run


class TestReviewPrHappyPath:
    def test_posts_comment_with_body_and_severity_marker(self) -> None:
        gh = _capturing_gh(stdout="https://github.com/o/r/pull/1#issuecomment-9")
        result = review_pr(
            "https://github.com/o/r/pull/1",
            _SMALL_DIFF,
            panel_fn=lambda _prompt: _CANNED_REVIEW,
            gh_runner=gh,
        )

        assert isinstance(result, ReviewResult)
        assert result.posted is True
        assert result.finding_count == 4
        assert result.severities == {"critical": 1, "high": 1, "medium": 2, "low": 0}

        # Posted via `gh pr comment <url> --body-file <tmp>` — never inline.
        args = gh.captured["args"]
        assert args[:3] == ["pr", "comment", "https://github.com/o/r/pull/1"]
        assert "--body-file" in args
        assert "--body" not in args  # inline body would mangle backticks

        body = gh.captured["body"]
        # The panel's findings are carried verbatim...
        assert "[CRITICAL] src/x.py:10" in body
        assert "VERDICT: REQUEST_CHANGES" in body
        # ...and the machine-greppable marker is on its own line.
        assert "<!-- review: critical=1 high=1 medium=2 low=0 -->" in body
        marker_lines = [ln for ln in body.splitlines() if ln.startswith("<!-- review:")]
        assert len(marker_lines) == 1

    def test_prompt_carries_diff_and_demands_severity_and_verdict(self) -> None:
        """The parsing contract: the prompt must embed the diff and ask for
        per-finding severity tags + an explicit verdict line."""
        captured: dict = {}

        def panel(prompt: str) -> str:
            captured["prompt"] = prompt
            return "No issues found.\nVERDICT: APPROVE - looks correct\n"

        review_pr(
            "https://github.com/o/r/pull/2",
            "diff --git a/z.py b/z.py\n+ZZZ_UNIQUE\n",
            panel_fn=panel,
            gh_runner=_capturing_gh(),
        )
        prompt = captured["prompt"]
        assert "ZZZ_UNIQUE" in prompt  # the diff was handed to the panel
        assert "[CRITICAL]" in prompt and "[HIGH]" in prompt
        assert "VERDICT:" in prompt

    def test_clean_review_posts_zero_findings(self) -> None:
        gh = _capturing_gh()
        result = review_pr(
            "https://github.com/o/r/pull/3",
            _SMALL_DIFF,
            panel_fn=lambda _p: "Nothing wrong.\nVERDICT: APPROVE - clean\n",
            gh_runner=gh,
        )
        assert result.posted is True
        assert result.finding_count == 0
        assert result.severities == {"critical": 0, "high": 0, "medium": 0, "low": 0}
        assert "<!-- review: critical=0 high=0 medium=0 low=0 -->" in gh.captured["body"]


class TestReviewPrFailSoft:
    def test_panel_raising_returns_not_posted_and_never_calls_gh(self) -> None:
        called = {"gh": False}

        def boom(_prompt: str) -> str:
            raise RuntimeError("llm down")

        def gh(_args: list[str]) -> tuple[int, str, str]:
            called["gh"] = True
            return 0, "", ""

        result = review_pr("url", _SMALL_DIFF, panel_fn=boom, gh_runner=gh)
        assert result.posted is False
        assert result.finding_count == 0
        assert result.severities == {}
        assert called["gh"] is False  # never post when the panel failed
        assert "panel error" in result.detail
        assert "llm down" in result.detail

    def test_panel_empty_review_not_posted(self) -> None:
        called = {"gh": False}

        def gh(_args: list[str]) -> tuple[int, str, str]:
            called["gh"] = True
            return 0, "", ""

        result = review_pr("url", _SMALL_DIFF, panel_fn=lambda _p: "   \n", gh_runner=gh)
        assert result.posted is False
        assert called["gh"] is False
        assert "empty" in result.detail

    def test_oversized_diff_skipped_without_calling_panel(self) -> None:
        called = {"panel": False, "gh": False}

        def panel(_prompt: str) -> str:
            called["panel"] = True
            return _CANNED_REVIEW

        def gh(_args: list[str]) -> tuple[int, str, str]:
            called["gh"] = True
            return 0, "", ""

        big_diff = "\n".join(f"+line {i}" for i in range(50))
        result = review_pr("url", big_diff, panel_fn=panel, gh_runner=gh, max_diff_lines=10)
        assert result.posted is False
        assert called["panel"] is False  # cost cap short-circuits before the LLM
        assert called["gh"] is False
        assert "too large" in result.detail
        assert "50 lines" in result.detail

    def test_gh_failure_returns_not_posted_with_severities_still_parsed(self) -> None:
        gh = _capturing_gh(rc=1, stderr="gh: not authenticated")
        result = review_pr(
            "url",
            _SMALL_DIFF,
            panel_fn=lambda _p: _CANNED_REVIEW,
            gh_runner=gh,
        )
        assert result.posted is False
        assert "rc=1" in result.detail
        # The review still ran, so severities are populated even though the
        # post failed — useful for logging/metrics.
        assert result.finding_count == 4
        assert result.severities["critical"] == 1

    def test_gh_runner_raising_returns_not_posted(self) -> None:
        def gh(_args: list[str]) -> tuple[int, str, str]:
            raise OSError("gh binary vanished")

        result = review_pr(
            "url",
            _SMALL_DIFF,
            panel_fn=lambda _p: _CANNED_REVIEW,
            gh_runner=gh,
        )
        assert result.posted is False
        assert "gh error" in result.detail


class TestDefaultPanelFn:
    def test_wraps_call_llm_and_returns_text(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "sibyl.learning.claude_print_invoker.call_llm",
            lambda prompt, **kw: ("the review text", "claude"),
        )
        assert pr_review.default_panel_fn("prompt") == "the review text"

    def test_raises_when_all_providers_fail(self, monkeypatch) -> None:
        import pytest

        monkeypatch.setattr(
            "sibyl.learning.claude_print_invoker.call_llm",
            lambda prompt, **kw: (None, "none"),
        )
        with pytest.raises(RuntimeError, match="unavailable"):
            pr_review.default_panel_fn("prompt")


class TestSeverityParsing:
    def test_case_insensitive_and_ignores_prose(self) -> None:
        text = (
            "[High] a.py:1 - x\n"
            "**[critical]** b.py:2 - y\n"
            "This is not a critical problem, just noting.\n"  # prose must NOT count
            "VERDICT: REQUEST_CHANGES - fix them\n"
        )
        counts = pr_review._count_severities(text)
        assert counts == {"critical": 1, "high": 1, "medium": 0, "low": 0}
