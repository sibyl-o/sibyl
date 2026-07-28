"""Tests for :mod:`sibyl.monitoring.incident_github`.

``GitHubClient`` is a thin, testable wrapper over the ``gh`` CLI: every
mutation is retried with backoff on transient errors, close/reopen are
idempotent against an "already" state, and reads never raise. All tests
inject a fake runner scripting ``(rc, out, err)`` per call — no real
``gh`` process, no network.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from sibyl.monitoring.incident_github import GitHubClient, GitHubError


def _scripted_runner(*responses: tuple[int, str, str]):
    """Fake GhRunner that returns ``responses`` in order, recording argv."""
    calls: list[list[str]] = []
    remaining = list(responses)

    def run(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        if not remaining:
            raise AssertionError(f"runner called more times than scripted; args={args}")
        return remaining.pop(0)

    run.calls = calls  # type: ignore[attr-defined]
    return run


def _client(runner, **kwargs) -> GitHubClient:
    sleeps: list[float] = []
    kwargs.setdefault("sleep", sleeps.append)
    client = GitHubClient("sibyl-o/sibyl", "gh-token-fake", runner=runner, **kwargs)
    client.sleeps = sleeps  # type: ignore[attr-defined]
    return client


# ── create_issue ──────────────────────────────────────────────────────


def test_create_issue_builds_argv_and_parses_number() -> None:
    runner = _scripted_runner((0, "https://github.com/sibyl-o/sibyl/issues/42\n", ""))
    client = _client(runner)

    number = client.create_issue("Kill switch tripped", "body text", ["incident", "crypto"])

    assert number == 42
    (args,) = runner.calls
    assert args[0:2] == ["issue", "create"]
    assert "--title" in args
    assert args[args.index("--title") + 1] == "Kill switch tripped"
    assert "--body" in args
    assert args[args.index("--body") + 1] == "body text"
    # one --label per label
    label_indices = [i for i, a in enumerate(args) if a == "--label"]
    assert len(label_indices) == 2
    labels = [args[i + 1] for i in label_indices]
    assert labels == ["incident", "crypto"]
    assert "--repo" in args
    assert args[args.index("--repo") + 1] == "sibyl-o/sibyl"


def test_create_issue_raises_when_number_unparseable() -> None:
    runner = _scripted_runner((0, "no url here\n", ""))
    client = _client(runner)

    with pytest.raises(GitHubError):
        client.create_issue("t", "b", [])


def test_create_issue_is_single_attempt_no_retry_on_retryable_stderr() -> None:
    """create is non-idempotent — a transient 502 whose create actually
    SUCCEEDED server-side must not be retried into a second, duplicate issue.
    A single failed attempt raises immediately: one runner call, no sleep."""
    runner = _scripted_runner((1, "", "502 Bad Gateway"))
    client = _client(runner)

    with pytest.raises(GitHubError):
        client.create_issue("t", "b", [])

    assert len(runner.calls) == 1
    assert client.sleeps == []  # type: ignore[attr-defined]


def test_create_issue_non_retryable_error_raises_immediately_no_sleep() -> None:
    runner = _scripted_runner((1, "", "validation failed"))
    client = _client(runner)

    with pytest.raises(GitHubError):
        client.create_issue("t", "b", [])

    assert len(runner.calls) == 1
    assert client.sleeps == []  # type: ignore[attr-defined]


# ── retry / backoff (exercised via `comment` — create_issue is single-attempt) ──


def test_comment_retryable_error_retries_then_succeeds() -> None:
    runner = _scripted_runner(
        (1, "", "API rate limit exceeded"),
        (0, "", ""),
    )
    client = _client(runner)

    client.comment(7, "status update")

    assert len(runner.calls) == 2
    assert len(client.sleeps) == 1  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "stderr",
    [
        "secondary rate limit hit",
        "abuse detection triggered",
        "HTTP 429 Too Many Requests",
        "502 Bad Gateway",
        "503 Service Unavailable",
    ],
)
def test_comment_retryable_error_patterns(stderr: str) -> None:
    runner = _scripted_runner(
        (1, "", stderr),
        (0, "", ""),
    )
    client = _client(runner)

    client.comment(7, "status update")

    assert len(client.sleeps) == 1  # type: ignore[attr-defined]


def test_comment_retries_exhausted_raises() -> None:
    runner = _scripted_runner(
        (1, "", "502 Bad Gateway"),
        (1, "", "502 Bad Gateway"),
        (1, "", "502 Bad Gateway"),
    )
    client = _client(runner, max_retries=2)

    with pytest.raises(GitHubError):
        client.comment(7, "status update")

    assert len(runner.calls) == 3  # initial attempt + 2 retries
    assert len(client.sleeps) == 2  # type: ignore[attr-defined]


# ── comment ────────────────────────────────────────────────────────────


def test_comment_builds_argv() -> None:
    runner = _scripted_runner((0, "", ""))
    client = _client(runner)

    client.comment(5, "status update")

    (args,) = runner.calls
    assert args[0:2] == ["issue", "comment"]
    assert args[2] == "5"
    assert "--body" in args
    assert args[args.index("--body") + 1] == "status update"
    assert "--repo" in args


def test_comment_non_retryable_raises() -> None:
    runner = _scripted_runner((1, "", "not found"))
    client = _client(runner)

    with pytest.raises(GitHubError):
        client.comment(5, "x")


# ── add_label ─────────────────────────────────────────────────────────


def test_add_label_builds_argv() -> None:
    runner = _scripted_runner((0, "", ""))
    client = _client(runner)

    client.add_label(5, "follow-up")

    (args,) = runner.calls
    assert args[0:2] == ["issue", "edit"]
    assert args[2] == "5"
    assert "--add-label" in args
    assert args[args.index("--add-label") + 1] == "follow-up"
    assert "--repo" in args


def test_add_label_retries_on_transient_error() -> None:
    runner = _scripted_runner(
        (1, "", "502 Bad Gateway"),
        (0, "", ""),
    )
    client = _client(runner)

    client.add_label(5, "follow-up")

    assert len(runner.calls) == 2
    assert len(client.sleeps) == 1  # type: ignore[attr-defined]


def test_add_label_non_retryable_raises() -> None:
    runner = _scripted_runner((1, "", "not found"))
    client = _client(runner)

    with pytest.raises(GitHubError):
        client.add_label(5, "follow-up")


# ── close / reopen idempotency ────────────────────────────────────────


def test_close_success() -> None:
    runner = _scripted_runner((0, "", ""))
    client = _client(runner)

    client.close(5, "resolved")

    (args,) = runner.calls
    assert args[0:2] == ["issue", "close"]
    assert args[2] == "5"
    assert "--comment" in args
    assert args[args.index("--comment") + 1] == "resolved"
    assert "--repo" in args


def test_close_already_closed_does_not_raise() -> None:
    runner = _scripted_runner((1, "", "issue #5 already closed"))
    client = _client(runner)

    client.close(5, "resolved")  # must not raise

    assert len(runner.calls) == 1
    assert client.sleeps == []  # type: ignore[attr-defined]


def test_close_already_case_insensitive() -> None:
    runner = _scripted_runner((1, "", "Issue Already Closed"))
    client = _client(runner)

    client.close(5, "resolved")


def test_reopen_success() -> None:
    runner = _scripted_runner((0, "", ""))
    client = _client(runner)

    client.reopen(5, "recurred")

    (args,) = runner.calls
    assert args[0:2] == ["issue", "reopen"]
    assert args[2] == "5"
    assert "--repo" in args


def test_reopen_already_open_does_not_raise() -> None:
    runner = _scripted_runner((1, "", "issue #5 is already open"))
    client = _client(runner)

    client.reopen(5, "recurred")  # must not raise

    assert len(runner.calls) == 1
    assert client.sleeps == []  # type: ignore[attr-defined]


def test_close_non_already_non_retryable_raises() -> None:
    runner = _scripted_runner((1, "", "permission denied"))
    client = _client(runner)

    with pytest.raises(GitHubError):
        client.close(5, "resolved")


def test_close_already_checked_before_retry_classification() -> None:
    """An 'already' stderr that ALSO happens to look retryable (e.g. contains
    '429') must still short-circuit to success — idempotency wins."""
    runner = _scripted_runner((1, "", "already closed (429 cached response)"))
    client = _client(runner)

    client.close(5, "resolved")

    assert len(runner.calls) == 1
    assert client.sleeps == []  # type: ignore[attr-defined]


def test_close_retry_then_already_does_not_raise() -> None:
    """A transient 502 whose close actually SUCCEEDED server-side, then a
    retry that comes back 'already closed', must not raise — else
    run_close_sweep/reconcile would mislabel the incident as still open.
    The 'already' re-check must happen on EVERY re-run inside the retry
    loop, not just the first attempt."""
    runner = _scripted_runner(
        (1, "", "502 Bad Gateway"),
        (1, "", "issue #5 already closed"),
    )
    client = _client(runner)

    client.close(5, "resolved")  # must not raise

    assert len(runner.calls) == 2
    assert len(client.sleeps) == 1  # type: ignore[attr-defined]


# ── list_open_incident_issues ───────────────────────────────────────────


def test_list_open_incident_issues_parses_json_array() -> None:
    payload = '[{"number": 1, "title": "a", "body": "x"}, {"number": 2, "title": "b", "body": "y"}]'
    runner = _scripted_runner((0, payload, ""))
    client = _client(runner)

    result = client.list_open_incident_issues()

    assert result == [
        {"number": 1, "title": "a", "body": "x"},
        {"number": 2, "title": "b", "body": "y"},
    ]
    (args,) = runner.calls
    assert args[0:2] == ["issue", "list"]
    assert "--state" in args
    assert args[args.index("--state") + 1] == "open"
    assert "--label" in args
    assert args[args.index("--label") + 1] == "incident"
    assert "--json" in args
    assert args[args.index("--json") + 1] == "number,title,body"
    # gh issue list defaults to 30 — >30 open incident issues would silently
    # truncate the adopt-scan and cause duplicate creates.
    assert "--limit" in args
    assert args[args.index("--limit") + 1] == "200"


def test_list_open_incident_issues_returns_empty_on_rc_nonzero() -> None:
    runner = _scripted_runner((1, "", "boom"))
    client = _client(runner)

    assert client.list_open_incident_issues() == []


def test_list_open_incident_issues_returns_empty_on_bad_json() -> None:
    runner = _scripted_runner((0, "not json", ""))
    client = _client(runner)

    assert client.list_open_incident_issues() == []


def test_list_open_incident_issues_never_retries() -> None:
    runner = _scripted_runner((1, "", "502 Bad Gateway"))
    client = _client(runner)

    assert client.list_open_incident_issues() == []
    assert len(runner.calls) == 1
    assert client.sleeps == []  # type: ignore[attr-defined]


# ── issue_state ──────────────────────────────────────────────────────


def test_issue_state_open() -> None:
    runner = _scripted_runner((0, '{"state": "OPEN"}', ""))
    client = _client(runner)

    assert client.issue_state(5) == "OPEN"
    (args,) = runner.calls
    assert args[0:2] == ["issue", "view"]
    assert args[2] == "5"
    assert "--json" in args
    assert args[args.index("--json") + 1] == "state"


def test_issue_state_closed() -> None:
    runner = _scripted_runner((0, '{"state": "CLOSED"}', ""))
    client = _client(runner)

    assert client.issue_state(5) == "CLOSED"


def test_issue_state_none_on_rc_nonzero() -> None:
    runner = _scripted_runner((1, "", "not found"))
    client = _client(runner)

    assert client.issue_state(5) is None


def test_issue_state_none_on_bad_json() -> None:
    runner = _scripted_runner((0, "not json", ""))
    client = _client(runner)

    assert client.issue_state(5) is None


def test_issue_state_never_retries() -> None:
    runner = _scripted_runner((1, "", "503 Service Unavailable"))
    client = _client(runner)

    assert client.issue_state(5) is None
    assert len(runner.calls) == 1
    assert client.sleeps == []  # type: ignore[attr-defined]


# ── from_env ─────────────────────────────────────────────────────────


def test_from_env_none_when_token_unset() -> None:
    env = {k: v for k, v in os.environ.items() if k != "SIBYL_INCIDENTS_GH_TOKEN"}
    with patch.dict(os.environ, env, clear=True):
        assert GitHubClient.from_env() is None


def test_from_env_none_when_token_empty() -> None:
    with patch.dict(os.environ, {"SIBYL_INCIDENTS_GH_TOKEN": ""}, clear=False):
        assert GitHubClient.from_env() is None


def test_from_env_returns_client_when_token_set() -> None:
    with patch.dict(
        os.environ,
        {"SIBYL_INCIDENTS_GH_TOKEN": "tok", "SIBYL_INCIDENTS_GH_REPO": "acme/widgets"},
        clear=False,
    ):
        client = GitHubClient.from_env()

    assert client is not None
    assert client.repo == "acme/widgets"


def test_from_env_default_repo() -> None:
    with patch.dict(os.environ, {"SIBYL_INCIDENTS_GH_TOKEN": "tok"}, clear=False):
        env_no_repo = {k: v for k, v in os.environ.items() if k != "SIBYL_INCIDENTS_GH_REPO"}
        with patch.dict(os.environ, env_no_repo, clear=True):
            client = GitHubClient.from_env()

    assert client is not None
    assert client.repo == "sibyl-o/sibyl"


# ── default runner (env + --repo wiring) ────────────────────────────────


def test_default_runner_invokes_gh_with_token_env_and_repo() -> None:
    """When no runner is injected, the client builds one that shells out to
    ``gh`` with GH_TOKEN/GH_PROMPT_DISABLED in the env and --repo appended."""
    captured: dict = {}

    def fake_subprocess_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")

        class _Proc:
            returncode = 0
            stdout = "https://github.com/sibyl-o/sibyl/issues/9\n"
            stderr = ""

        return _Proc()

    with patch("sibyl.monitoring.incident_github.subprocess.run", fake_subprocess_run):
        client = GitHubClient("sibyl-o/sibyl", "my-token")
        number = client.create_issue("t", "b", [])

    assert number == 9
    assert captured["argv"][0] == "gh"
    assert "--repo" in captured["argv"]
    assert captured["argv"][captured["argv"].index("--repo") + 1] == "sibyl-o/sibyl"
    assert captured["env"]["GH_TOKEN"] == "my-token"
    assert captured["env"]["GH_PROMPT_DISABLED"] == "1"
