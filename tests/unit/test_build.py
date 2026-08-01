"""Tests for `sibyl.build` — which SHA did THIS process import? (2026-07-31)

Why this exists: every measurement-bearing daemon on the production host runs
`Restart=always`, and the journal shows 6 unattended restarts between
2026-07-27 and 2026-07-30 while 40 commits landed. Each silently re-imported
whatever was on disk. No deploy script can observe that after the fact, which
is why the answer has to be stamped into the emitted data.
"""

from __future__ import annotations

import json

import pytest

from sibyl import build as build_mod


@pytest.fixture(autouse=True)
def _clear_git_cache():
    """`_from_git` is lru_cached; a leaked entry would cross-contaminate.

    Guarded with getattr because several tests below monkeypatch `_from_git`
    with a plain lambda, which has no `cache_clear` — an unguarded call makes
    this fixture order-dependent, which is exactly the flakiness it exists to
    prevent.
    """

    def _clear():
        clear = getattr(build_mod._from_git, "cache_clear", None)
        if clear is not None:
            clear()

    _clear()
    yield
    _clear()


class TestResolutionOrder:
    def test_env_wins(self, monkeypatch):
        monkeypatch.setenv("SIBYL_BUILD_SHA", "abc123")
        assert build_mod.build_sha() == "abc123"

    def test_env_is_authoritative_because_systemd_pins_it_at_exec(self, monkeypatch):
        """The point of preferring env: a daemon that was NOT restarted keeps
        reporting its OLD sha even when the stamp file has moved on. Simulate
        exactly that — env says old, stamp says new, env must win."""
        monkeypatch.setenv("SIBYL_BUILD_SHA", "old_sha")
        monkeypatch.setattr(build_mod, "_from_stamp", lambda: "new_sha")
        assert build_mod.build_sha() == "old_sha"

    def test_stamp_file_fallback(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        (tmp_path / "data" / "deploy").mkdir(parents=True)
        (tmp_path / "data" / "deploy" / "build_stamp.json").write_text(
            json.dumps({"sha": "from_stamp", "synced_at": "x", "uv_lock_sha256": "y"})
        )
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        assert build_mod.build_sha() == "from_stamp"

    def test_returns_none_not_a_placeholder_when_nothing_resolves(self, monkeypatch, tmp_path):
        """None, never a fabricated string: an ABSENT provenance field is
        honest; a wrong one silently corrupts the audit trail it exists for."""
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        monkeypatch.setattr(build_mod, "_from_git", lambda: None)
        assert build_mod.build_sha() is None

    def test_blank_env_does_not_count_as_set(self, monkeypatch):
        monkeypatch.setenv("SIBYL_BUILD_SHA", "   ")
        monkeypatch.setattr(build_mod, "_from_stamp", lambda: "stamp")
        assert build_mod.build_sha() == "stamp"


class TestNoEagerSubprocess:
    def test_env_path_never_forks(self, monkeypatch):
        """This module is imported by EVERY sibyl process. An env lookup is
        microseconds; a fork is not. Pin that the git path is never reached
        when the env is set."""

        def _boom(*a, **kw):
            raise AssertionError("subprocess must not run when SIBYL_BUILD_SHA is set")

        monkeypatch.setenv("SIBYL_BUILD_SHA", "abc123")
        monkeypatch.setattr(build_mod.subprocess, "run", _boom)
        assert build_mod.build_sha() == "abc123"

    def test_git_path_is_failsoft(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)

        def _boom(*a, **kw):
            raise OSError("no git here")

        monkeypatch.setattr(build_mod.subprocess, "run", _boom)
        assert build_mod.build_sha() is None  # never raises into a caller


class TestProvenance:
    """The caveat must travel with the value: source="stamp_file" can
    over-claim (a stale daemon reading a fresh stamp reports the new sha)
    while source="env" cannot. Conflating them launders the caveat away."""

    def test_reports_env_source(self, monkeypatch):
        monkeypatch.setenv("SIBYL_BUILD_SHA", "abc123")
        assert build_mod.build_provenance() == {"sha": "abc123", "source": "env"}

    def test_reports_stamp_source(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        (tmp_path / "data" / "deploy").mkdir(parents=True)
        (tmp_path / "data" / "deploy" / "build_stamp.json").write_text('{"sha": "s1"}')
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        assert build_mod.build_provenance() == {"sha": "s1", "source": "stamp_file"}

    def test_reports_nothing_when_unresolvable(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        monkeypatch.setattr(build_mod, "_from_git", lambda: None)
        assert build_mod.build_provenance() == {"sha": None, "source": None}

    def test_malformed_stamp_is_not_fatal(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        (tmp_path / "data" / "deploy").mkdir(parents=True)
        (tmp_path / "data" / "deploy" / "build_stamp.json").write_text("{not json")
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        monkeypatch.setattr(build_mod, "_from_git", lambda: None)
        assert build_mod.build_sha() is None

    # `{not json` is a ValueError, which the except clause caught. WELL-FORMED
    # JSON that simply is not an object reaches `.get` and raises AttributeError,
    # which it did NOT catch — so the one malformed-stamp test passed while every
    # shape below escaped the module. PR review #2.
    @pytest.mark.parametrize("payload", ["[]", "null", '"sha"', "42", "true"])
    def test_valid_json_that_is_not_an_object_is_not_fatal(self, monkeypatch, tmp_path, payload):
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        (tmp_path / "data" / "deploy").mkdir(parents=True)
        (tmp_path / "data" / "deploy" / "build_stamp.json").write_text(payload)
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        monkeypatch.setattr(build_mod, "_from_git", lambda: None)
        assert build_mod.build_sha() is None
        assert build_mod.build_provenance() == {"sha": None, "source": None}


class TestProvenanceResolvesLazily:
    """PR review #7. The tuple form evaluated every resolver before iterating,
    so an authoritative env value still paid for a stamp read and a `git`
    subprocess whose results were discarded — and could still raise on a
    malformed stamp when the answer was already known."""

    def test_env_hit_never_touches_the_stamp_or_git(self, monkeypatch):
        monkeypatch.setenv("SIBYL_BUILD_SHA", "abc123")
        calls: list[str] = []
        monkeypatch.setattr(build_mod, "_from_stamp", lambda: calls.append("stamp") or "s")
        monkeypatch.setattr(build_mod, "_from_git", lambda: calls.append("git") or "g")
        assert build_mod.build_provenance() == {"sha": "abc123", "source": "env"}
        assert calls == [], f"resolution was not short-circuited: {calls}"

    def test_stamp_hit_never_touches_git(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        (tmp_path / "data" / "deploy").mkdir(parents=True)
        (tmp_path / "data" / "deploy" / "build_stamp.json").write_text('{"sha": "s1"}')
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        calls: list[str] = []
        monkeypatch.setattr(build_mod, "_from_git", lambda: calls.append("git") or "g")
        assert build_mod.build_provenance()["source"] == "stamp_file"
        assert calls == []


class TestPinnedShaIsEnvOnly:
    """PR review #3. The measurement path must not resolve the CHECKOUT.

    `build_sha()` falls back to the stamp file and git, so a daemon still
    running build A starts writing B into the append-only trade log the moment
    a deploy rewrites the stamp. `build_sha_pinned()` reports only what systemd
    pinned at exec — matching ocaml/lib/trading/trade_log.ml, which reads the
    env with no fallback and appends to the SAME file.
    """

    def test_returns_the_pinned_env_value(self, monkeypatch):
        monkeypatch.setenv("SIBYL_BUILD_SHA", "abc123")
        assert build_mod.build_sha_pinned() == "abc123"

    def test_does_not_fall_back_to_the_stamp_file(self, monkeypatch, tmp_path):
        """The over-claim this exists to prevent: an unwired process reading a
        stamp that a deploy just rewrote."""
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        (tmp_path / "data" / "deploy").mkdir(parents=True)
        (tmp_path / "data" / "deploy" / "build_stamp.json").write_text('{"sha": "NEW"}')
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        assert build_mod.build_sha_pinned() is None
        # ...while the general-purpose accessor deliberately still does.
        assert build_mod.build_sha() == "NEW"

    def test_does_not_fall_back_to_git(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        monkeypatch.setattr(build_mod, "_REPO_ROOT", tmp_path)
        monkeypatch.setattr(build_mod, "_from_git", lambda: "GITSHA")
        assert build_mod.build_sha_pinned() is None
