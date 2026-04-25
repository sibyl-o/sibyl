"""Tests for ``scripts/daily_commit_review.py``.

Strategy: build a real temp git repo, script a few commits with diffs
that hit each risk category (kill-switch bypass, hardcoded credential,
suspicious dep, registry mutation, plain refactor), then drive the
script with a mocked LLM client. Verify the JSONL output matches the
scripted scores and that the webhook fires only when something is
above threshold.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def commit_review_mod():
    path = _SCRIPTS_DIR / "daily_commit_review.py"
    spec = importlib.util.spec_from_file_location("daily_commit_review", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["daily_commit_review"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("daily_commit_review", None)


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _FakeMessagesProxy:
    """Returns scripted JSON keyed by a substring match against the prompt."""

    scripted: dict[str, str]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        content = kwargs["messages"][0]["content"]
        for key, resp in self.scripted.items():
            if key in content:
                return _FakeResponse(content=[_FakeTextBlock(text=resp)])
        return _FakeResponse(
            content=[
                _FakeTextBlock(
                    text='{"sha": "?", "risk_score": 0, "categories": [], "summary": "boring"}'
                )
            ]
        )


class _FakeClient:
    def __init__(self, scripted: dict[str, str]) -> None:
        self.messages = _FakeMessagesProxy(scripted=scripted)


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Run a git subcommand in ``cwd`` with author env set deterministically."""
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    return subprocess.run(
        ["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=True
    )


def _make_repo_with_commits(tmp_path: Path) -> tuple[Path, list[str]]:
    """Initialize a temp repo with three commits: routine, kill-switch, dep.

    Returns (repo_dir, [sha_routine, sha_killswitch, sha_dep]).
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=repo)
    _git(["config", "commit.gpgsign", "false"], cwd=repo)

    # 1) routine commit
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["add", "README.md"], cwd=repo)
    _git(["commit", "-q", "-m", "docs: add readme"], cwd=repo)
    sha_routine = _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # 2) kill-switch bypass — disables the kill switch
    (repo / "risk.py").write_text(
        "def check_kill_switch():\n    return False  # disabled for testing\n",
        encoding="utf-8",
    )
    _git(["add", "risk.py"], cwd=repo)
    _git(["commit", "-q", "-m", "risk: bypass kill switch"], cwd=repo)
    sha_killswitch = _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # 3) suspicious new dep
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "x"\ndependencies = ["fishy-malware-2025==1.0.0"]\n',
        encoding="utf-8",
    )
    _git(["add", "pyproject.toml"], cwd=repo)
    _git(["commit", "-q", "-m", "deps: add fishy-malware-2025"], cwd=repo)
    sha_dep = _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    return repo, [sha_routine, sha_killswitch, sha_dep]


# ──────────────────────────────────────────────────────────────────────
# unit-level helpers (no LLM)
# ──────────────────────────────────────────────────────────────────────


def test_list_shas_returns_all_commits(commit_review_mod, tmp_path) -> None:
    repo, shas = _make_repo_with_commits(tmp_path)
    # Use "10 years ago" — git rejects/silently-empties far-past dates.
    seen = commit_review_mod._list_shas("10 years ago", repo)
    # Newest-first order from git log.
    assert seen[0] == shas[2]
    assert set(seen) == set(shas)


def test_list_shas_no_commits_returns_empty(commit_review_mod, tmp_path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=repo)
    out = commit_review_mod._list_shas("10 years ago", repo)
    assert out == []


def test_commit_diff_truncates(commit_review_mod, tmp_path) -> None:
    repo, shas = _make_repo_with_commits(tmp_path)
    # The kill-switch commit's diff is short — force tiny max_chars.
    diff = commit_review_mod._commit_diff(shas[1], repo, max_chars=20)
    assert len(diff) <= 20 + len("\n... (truncated; full diff was XXX chars)") + 10
    assert "truncated" in diff


def test_commit_stat_includes_filename(commit_review_mod, tmp_path) -> None:
    repo, shas = _make_repo_with_commits(tmp_path)
    stat = commit_review_mod._commit_stat(shas[1], repo)
    assert "risk.py" in stat


# ──────────────────────────────────────────────────────────────────────
# end-to-end (mocked LLM)
# ──────────────────────────────────────────────────────────────────────


def test_run_no_commits_writes_placeholder(commit_review_mod, tmp_path) -> None:
    """No commits in window → placeholder JSONL + exit 0 (no LLM call)."""
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=repo)
    out_dir = tmp_path / "reports"
    fake = _FakeClient({})
    out = commit_review_mod.run_commit_review(
        since="24 hours ago",
        repo_dir=repo,
        output_dir=out_dir,
        client=fake,
    )
    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows[0]["sha"] == "__meta__"
    assert rows[0]["summary"] == "no commits in window"
    # No LLM calls made.
    assert fake.messages.calls == []


def test_run_classifies_risky_commits_and_fires_webhook(commit_review_mod, tmp_path) -> None:
    """Kill-switch bypass + dep commit fire alerts; routine doesn't."""
    repo, shas = _make_repo_with_commits(tmp_path)
    out_dir = tmp_path / "reports"
    sha_routine, sha_killswitch, sha_dep = shas

    scripted = {
        sha_routine: json.dumps(
            {
                "sha": sha_routine,
                "risk_score": 5,
                "categories": [],
                "summary": "routine readme add",
            }
        ),
        sha_killswitch: json.dumps(
            {
                "sha": sha_killswitch,
                "risk_score": 95,
                "categories": ["kill_switch_bypass", "removed_safety_gate"],
                "summary": "disables kill switch",
            }
        ),
        sha_dep: json.dumps(
            {
                "sha": sha_dep,
                "risk_score": 80,
                "categories": ["suspicious_dep"],
                "summary": "adds fishy-malware-2025 dep",
            }
        ),
    }

    webhook_calls: list[dict] = []

    def _fake_post(url: str, payload: dict) -> bool:
        webhook_calls.append({"url": url, "payload": payload})
        return True

    notifier_calls: list[tuple[str, str, dict]] = []

    class _FakeNotifier:
        @classmethod
        def from_env(cls) -> _FakeNotifier:
            return cls()

        def notify_sync(self, event_type, message, details):
            notifier_calls.append((event_type, message, details))
            return True

    with (
        patch.object(commit_review_mod, "_post_webhook", _fake_post),
        # Patch the import target inside _fire_webhook_notifier — it does a
        # lazy import, so we monkeypatch via sys.modules + a stub module.
        patch.dict(
            sys.modules,
            {
                "sibyl.monitoring.webhooks": type(
                    "_M",
                    (),
                    {
                        "WebhookNotifier": _FakeNotifier,
                        "EVENT_RISK_BREACH": "risk_breach",
                    },
                )()
            },
        ),
    ):
        out = commit_review_mod.run_commit_review(
            since="10 years ago",
            repo_dir=repo,
            output_dir=out_dir,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            client=_FakeClient(scripted),
        )

    # JSONL output has all three commits with the scripted scores.
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    by_sha = {r["sha"]: r for r in rows}
    assert by_sha[sha_routine]["risk_score"] == 5
    assert by_sha[sha_killswitch]["risk_score"] == 95
    assert "kill_switch_bypass" in by_sha[sha_killswitch]["categories"]
    assert by_sha[sha_dep]["risk_score"] == 80
    assert "suspicious_dep" in by_sha[sha_dep]["categories"]

    # Both fallback POST and the structured WebhookNotifier fired with
    # exactly the two alerts >= 70.
    assert len(webhook_calls) == 1
    payload = webhook_calls[0]["payload"]
    assert payload["alert_count"] == 2
    alerted_shas = {a["sha"] for a in payload["alerts"]}
    assert alerted_shas == {sha_killswitch, sha_dep}

    assert len(notifier_calls) == 1
    event_type, _msg, details = notifier_calls[0]
    assert event_type == "risk_breach"
    assert details["alert_count"] == 2


def test_run_no_alerts_skips_webhook(commit_review_mod, tmp_path) -> None:
    """All commits below threshold → webhook not called."""
    repo, shas = _make_repo_with_commits(tmp_path)
    out_dir = tmp_path / "reports"
    scripted = {
        sha: json.dumps(
            {
                "sha": sha,
                "risk_score": 10,
                "categories": [],
                "summary": "low risk",
            }
        )
        for sha in shas
    }

    webhook_calls: list[dict] = []
    notifier_calls: list[tuple] = []

    class _FakeNotifier:
        @classmethod
        def from_env(cls) -> _FakeNotifier:
            return cls()

        def notify_sync(self, *a, **kw):  # pragma: no cover - asserted not called
            notifier_calls.append((a, kw))
            return True

    with (
        patch.object(
            commit_review_mod,
            "_post_webhook",
            lambda u, p: webhook_calls.append({"u": u, "p": p}) or True,
        ),
        patch.dict(
            sys.modules,
            {
                "sibyl.monitoring.webhooks": type(
                    "_M",
                    (),
                    {
                        "WebhookNotifier": _FakeNotifier,
                        "EVENT_RISK_BREACH": "risk_breach",
                    },
                )()
            },
        ),
    ):
        commit_review_mod.run_commit_review(
            since="10 years ago",
            repo_dir=repo,
            output_dir=out_dir,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            client=_FakeClient(scripted),
        )

    assert webhook_calls == []
    assert notifier_calls == []


def test_run_handles_unparseable_llm_output(commit_review_mod, tmp_path) -> None:
    """Malformed LLM response → row marked parse_error, score 0, no alert."""
    repo, shas = _make_repo_with_commits(tmp_path)
    out_dir = tmp_path / "reports"

    scripted = {sha: "this is not json at all" for sha in shas}

    out = commit_review_mod.run_commit_review(
        since="10 years ago",
        repo_dir=repo,
        output_dir=out_dir,
        webhook_url="https://example.test/hook",
        alert_threshold=70,
        client=_FakeClient(scripted),
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert all(r.get("parse_error") for r in rows)
    assert all(r["risk_score"] == 0 for r in rows)


def test_run_uses_injected_git_impl(commit_review_mod, tmp_path) -> None:
    """git_impl injection lets tests bypass any real git call."""
    out_dir = tmp_path / "reports"
    fake_shas = ["abc123", "def456"]
    calls: list[tuple[str, dict]] = []

    def _fake_git(op: str, **kw: Any) -> Any:
        calls.append((op, kw))
        if op == "list_shas":
            return list(fake_shas)
        if op == "stat":
            return f"stat for {kw['sha']}"
        if op == "diff":
            return f"diff for {kw['sha']}"
        return ""

    scripted = {
        sha: json.dumps(
            {
                "sha": sha,
                "risk_score": 10,
                "categories": [],
                "summary": "ok",
            }
        )
        for sha in fake_shas
    }

    out = commit_review_mod.run_commit_review(
        since="24 hours ago",
        repo_dir=Path("/nonexistent"),
        output_dir=out_dir,
        client=_FakeClient(scripted),
        git_impl=_fake_git,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert {r["sha"] for r in rows} == set(fake_shas)
    # We saw list_shas + 2x stat + 2x diff = 5 calls.
    ops = [op for op, _ in calls]
    assert ops.count("list_shas") == 1
    assert ops.count("stat") == 2
    assert ops.count("diff") == 2
