"""Tests for the A3 ``/api/portal/chatops/overview`` composer.

The composer folds the ChatOps page's boot reads (pending / recent chat
actions, voice + photo intake, scrapers, digests, lessons) into one
response. Each sub-section is best-effort — a failure in one degrades
that section's value to an ``error`` key while the rest of the response
still renders. The tests below pin:

1. Happy path — every expected section key present, none erroring.
2. Each sub-section soft-fails to an ``error`` key without taking the
   whole endpoint (or its siblings) down.

The tests opt out of bearer-middleware auth + PG via the same fixture
pattern as ``test_portal_tomorrow.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "models").mkdir()
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


# ─────────────────────────────────────────────────────────────────────
# Test fakes for each sub-producer
# ─────────────────────────────────────────────────────────────────────


class _FakeAction:
    """Stand-in for a ChatAction dataclass row (see _chat_action_to_dict)."""

    def __init__(self, action_id: int, kind: str, status: str) -> None:
        self.action_id = action_id
        self.kind = kind
        self.payload = {"reason": "test"}
        self.requested_by = "tester"
        self.requested_at = datetime(2026, 5, 18, tzinfo=UTC)
        self.expires_at = None
        self.status = status
        self.resolved_at = None
        self.resolved_by = None
        self.consumed_at = None
        self.consumed_outcome = None
        self.session_id = "s1"


class _FakeChatActions:
    def pending(self, *, kinds: Any = None, limit: int = 50) -> list[_FakeAction]:
        return [_FakeAction(1, "HALT", "pending")]

    def list_recent(self, *, kind: Any = None, limit: int = 50) -> list[_FakeAction]:
        return [_FakeAction(2, "TRADE", "confirmed")]


def _install_happy_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch every producer the composite touches to return clean data."""
    monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", lambda *a, **k: _FakeChatActions())

    from sibyl.learning.lessons import Lesson

    sample = Lesson(
        id=1,
        created_at=datetime(2026, 5, 17, tzinfo=UTC),
        source="auto:tournament",
        kind="auto_promotion",
        summary="promoted equities_v8c to shadow",
        detail={},
        domain="equities",
    )

    class _FakeLessonsStore:
        def list_recent(self, **kwargs: Any) -> list[Lesson]:
            return [sample]

    monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", lambda: _FakeLessonsStore())


_SECTIONS = ("pending", "recent", "voice", "photo", "scrapers", "digests", "lessons")


# ─────────────────────────────────────────────────────────────────────
# Happy path
# ─────────────────────────────────────────────────────────────────────


class TestChatopsOverviewHappy:
    def test_returns_all_sections_populated(self, client, monkeypatch):
        """All sections present with non-error payloads."""
        _install_happy_fakes(monkeypatch)

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()

        assert "generated_at" in data
        for k in _SECTIONS:
            assert k in data, f"missing section: {k}"
            assert isinstance(data[k], dict)
            assert "error" not in data[k], f"section {k} unexpectedly errored: {data[k]}"

        # Spot-check the chat-action sections came through the serializer.
        assert data["pending"]["actions"][0]["action_id"] == 1
        assert data["pending"]["actions"][0]["kind"] == "HALT"
        assert data["recent"]["actions"][0]["action_id"] == 2

        # Lessons serialized via Lesson.to_dict().
        assert data["lessons"]["lessons"][0]["kind"] == "auto_promotion"

        # File-backed sections return their empty shapes on an empty tmp root.
        assert data["voice"]["items"] == []
        assert data["photo"]["items"] == []
        assert data["digests"]["digests"] == []
        # Scrapers come from the registered REGISTRY (independent of the tmp
        # data dir); on an empty scrape root every entry has output_count 0.
        assert isinstance(data["scrapers"]["scrapers"], list)
        assert all(s["output_count"] == 0 for s in data["scrapers"]["scrapers"])

    def test_digests_body_omitted_in_composite(self, client, monkeypatch, project_root):
        """Composite digests carry metadata + has_body, NOT the heavy content."""
        _install_happy_fakes(monkeypatch)
        digest_dir = project_root / "data" / "llm_reports"
        digest_dir.mkdir(parents=True, exist_ok=True)
        (digest_dir / "operator_brief_2026-05-18.md").write_text("# brief\nbody text")

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        digests = r.json()["digests"]["digests"]
        assert len(digests) == 1
        entry = digests[0]
        assert entry["filename"] == "operator_brief_2026-05-18.md"
        assert "content" not in entry  # body omitted in the composite
        assert entry["has_body"] is True

        # The still-standalone /digests route DOES return full content.
        r2 = client.get("/api/portal/chatops/digests?days=7")
        assert r2.status_code == 200
        standalone = r2.json()["digests"]
        assert standalone[0]["content"].startswith("# brief")


# ─────────────────────────────────────────────────────────────────────
# Soft-fail per section
# ─────────────────────────────────────────────────────────────────────


class TestChatopsOverviewSoftFail:
    """A failure in one producer must NOT take down sibling sections."""

    def test_pending_failure_isolated(self, client, monkeypatch):
        _install_happy_fakes(monkeypatch)

        class _BoomActions(_FakeChatActions):
            def pending(self, *, kinds: Any = None, limit: int = 50) -> list[_FakeAction]:
                raise RuntimeError("PG down")

        monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", lambda *a, **k: _BoomActions())

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["pending"]["error"]
        assert data["pending"]["actions"] == []
        # Siblings still intact.
        for k in ("recent", "voice", "photo", "scrapers", "digests", "lessons"):
            assert k in data
            assert "error" not in data[k], f"sibling {k} should not have errored"

    def test_lessons_failure_isolated(self, client, monkeypatch):
        _install_happy_fakes(monkeypatch)

        class _BoomStore:
            def list_recent(self, **kwargs: Any) -> list[Any]:
                raise RuntimeError("lessons PG down")

        monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", lambda: _BoomStore())

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["lessons"]["error"]
        assert data["lessons"]["lessons"] == []
        # Siblings intact.
        assert "error" not in data["pending"]
        assert "error" not in data["recent"]

    def test_recent_failure_isolated(self, client, monkeypatch):
        _install_happy_fakes(monkeypatch)

        class _BoomActions(_FakeChatActions):
            def list_recent(self, *, kind: Any = None, limit: int = 50) -> list[_FakeAction]:
                raise RuntimeError("recent boom")

        monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", lambda *a, **k: _BoomActions())

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["recent"]["error"]
        # pending (same class, different method) still succeeds.
        assert "error" not in data["pending"]
        assert data["pending"]["actions"][0]["action_id"] == 1

    def test_voice_failure_isolated(self, client, monkeypatch):
        """A raise inside the voice intake producer degrades only voice.

        voice + photo share ``_list_intake_dir``; patch it to raise only for
        the voice_notes subdir so the sibling photo section stays populated.
        """
        _install_happy_fakes(monkeypatch)

        real = _portal_routes()._list_intake_dir

        def _boom(directory: Path, **kwargs: Any) -> dict[str, Any]:
            if directory.name == "voice_notes":
                raise RuntimeError("voice intake boom")
            return real(directory, **kwargs)

        monkeypatch.setattr("sibyl.monitoring.portal_routes._list_intake_dir", _boom)

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["voice"]["error"]
        assert data["voice"]["items"] == []
        # Siblings — including photo, which shares the producer — stay clean.
        for k in ("pending", "recent", "photo", "scrapers", "digests", "lessons"):
            assert k in data
            assert "error" not in data[k], f"sibling {k} should not have errored"

    def test_photo_failure_isolated(self, client, monkeypatch):
        """A raise inside the photo intake producer degrades only photo."""
        _install_happy_fakes(monkeypatch)

        real = _portal_routes()._list_intake_dir

        def _boom(directory: Path, **kwargs: Any) -> dict[str, Any]:
            if directory.name == "photo_notes":
                raise RuntimeError("photo intake boom")
            return real(directory, **kwargs)

        monkeypatch.setattr("sibyl.monitoring.portal_routes._list_intake_dir", _boom)

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["photo"]["error"]
        assert data["photo"]["items"] == []
        for k in ("pending", "recent", "voice", "scrapers", "digests", "lessons"):
            assert k in data
            assert "error" not in data[k], f"sibling {k} should not have errored"

    def test_scrapers_failure_isolated(self, client, monkeypatch):
        """A raise inside the scrapers producer degrades only scrapers."""
        _install_happy_fakes(monkeypatch)

        def _boom(project_root: Path) -> dict[str, Any]:
            raise RuntimeError("scrapers boom")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._list_scrapers", _boom)

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["scrapers"]["error"]
        assert data["scrapers"]["scrapers"] == []
        for k in ("pending", "recent", "voice", "photo", "digests", "lessons"):
            assert k in data
            assert "error" not in data[k], f"sibling {k} should not have errored"

    def test_digests_failure_isolated(self, client, monkeypatch):
        """A raise inside the digests producer degrades only digests."""
        _install_happy_fakes(monkeypatch)

        def _boom(project_root: Path, days: int, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("digests boom")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._list_digests", _boom)

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["digests"]["error"]
        assert data["digests"]["digests"] == []
        for k in ("pending", "recent", "voice", "photo", "scrapers", "lessons"):
            assert k in data
            assert "error" not in data[k], f"sibling {k} should not have errored"

    def test_producer_level_error_dict_surfaces(self, client, monkeypatch):
        """The producers swallow internally + return an ``error``-keyed dict.

        The composite must surface that producer-level error dict verbatim
        (it does not re-wrap a clean return). Patch the *inner* dependency each
        producer catches so the producer itself takes its except branch and
        returns ``{..., "error": ...}`` — then assert that dict reaches the
        composite while siblings stay clean.
        """
        _install_happy_fakes(monkeypatch)

        # _list_scrapers wraps its whole body in try/except and returns an
        # error-keyed dict when REGISTRY access raises. Swap REGISTRY for an
        # object whose ``.keys()`` raises so the producer takes its own except
        # branch (NOT the composite's) and surfaces a producer-level error dict.
        class _BoomRegistry:
            def keys(self) -> Any:
                raise RuntimeError("registry keys boom")

        monkeypatch.setattr(
            "sibyl.research.browser_scrapers.REGISTRY",
            _BoomRegistry(),
        )

        r = client.get("/api/portal/chatops/overview")
        assert r.status_code == 200
        data = r.json()
        # Producer-level error dict surfaced through the composite.
        assert data["scrapers"]["error"]
        assert data["scrapers"]["scrapers"] == []
        # Siblings unaffected by the producer-internal failure.
        for k in ("pending", "recent", "voice", "photo", "digests", "lessons"):
            assert "error" not in data[k], f"sibling {k} should not have errored"


def _portal_routes() -> Any:
    """Return the portal_routes module (helper for monkeypatch targets)."""
    import sibyl.monitoring.portal_routes as pr

    return pr
