"""Tests for the chat-ops portal endpoints (OpenClaw integration).

Exercises:
- GET /api/portal/chatops/actions (pending|consumable|recent)
- POST /api/portal/chatops/actions/{id}/resolve (confirm|deny)
- GET /api/portal/chatops/intake/{voice,photo}
- GET /api/portal/chatops/scrapers
- GET /api/portal/chatops/scrapes/{source}
- POST /api/portal/chatops/scrapers/{source}/run (rate-limited)
- GET /api/portal/chatops/digests

Auth: SIBYL_AUTH_DISABLED=1 grants ADMIN, matching the rest of the
portal test suite (see ``test_portal_routes.py``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project tree with the dirs the chat-ops endpoints read."""
    (tmp_path / "data" / "audit").mkdir(parents=True)
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "data" / "recommendations").mkdir(parents=True)
    (tmp_path / "data" / "research" / "voice_notes").mkdir(parents=True)
    (tmp_path / "data" / "research" / "photo_notes").mkdir(parents=True)
    (tmp_path / "data" / "research" / "scrape").mkdir(parents=True)
    (tmp_path / "data" / "llm_reports").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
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

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_scraper_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_scraper_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


def _make_action(
    *,
    action_id: int = 1,
    kind: str = "HALT",
    status: str = "pending",
    payload: dict | None = None,
    session_id: str | None = None,
) -> MagicMock:
    """Mock ChatAction matching the dataclass shape ``_chat_action_to_dict`` reads."""
    a = MagicMock()
    now = datetime.now(UTC)
    a.action_id = action_id
    a.kind = kind
    a.payload = payload or {"reason": "test"}
    a.requested_by = "host:1:user"
    a.requested_at = now
    a.expires_at = now + timedelta(seconds=60)
    a.status = status
    a.resolved_at = now if status in ("confirmed", "denied", "consumed") else None
    a.resolved_by = "telegram:42" if status in ("confirmed", "denied", "consumed") else None
    a.consumed_at = now if status == "consumed" else None
    a.consumed_outcome = None
    a.session_id = session_id
    return a


# ─────────────────────────────────────────────────────────────────────
# Actions read endpoint
# ─────────────────────────────────────────────────────────────────────


class TestChatopsActions:
    def test_pending_returns_serialized_rows(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            inst = mock_cls.return_value
            inst.pending.return_value = [
                _make_action(action_id=1, kind="HALT"),
                _make_action(action_id=2, kind="GATE", payload={"ticker": "AAPL"}),
            ]
            r = client.get("/api/portal/chatops/actions?status=pending")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["count"] == 2
            assert body["status"] == "pending"
            assert {a["action_id"] for a in body["actions"]} == {1, 2}
            assert body["actions"][0]["kind"] == "HALT"
            assert body["actions"][1]["payload"] == {"ticker": "AAPL"}
            inst.pending.assert_called_once()

    def test_consumable_routes_to_consumable_method(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            inst = mock_cls.return_value
            inst.consumable.return_value = [_make_action(status="confirmed")]
            r = client.get("/api/portal/chatops/actions?status=consumable")
            assert r.status_code == 200
            assert r.json()["count"] == 1
            inst.consumable.assert_called_once()
            inst.pending.assert_not_called()

    def test_recent_routes_to_list_recent(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            inst = mock_cls.return_value
            inst.list_recent.return_value = [_make_action(status="consumed")]
            r = client.get("/api/portal/chatops/actions?status=recent&kind=PROMOTE")
            assert r.status_code == 200
            inst.list_recent.assert_called_once()
            kwargs = inst.list_recent.call_args.kwargs
            assert kwargs.get("kind") == "PROMOTE"

    def test_kind_filter_accepts_csv(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            inst = mock_cls.return_value
            inst.pending.return_value = []
            r = client.get("/api/portal/chatops/actions?kind=HALT,GATE")
            assert r.status_code == 200
            kinds = inst.pending.call_args.kwargs["kinds"]
            assert kinds == ["HALT", "GATE"]

    def test_invalid_kind_returns_400(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions"):
            r = client.get("/api/portal/chatops/actions?kind=BOGUS")
            assert r.status_code == 400

    def test_invalid_status_returns_422(self, client):
        # FastAPI's regex validator returns 422 for pattern mismatch.
        r = client.get("/api/portal/chatops/actions?status=zzz")
        assert r.status_code == 422

    def test_db_failure_returns_empty_with_error(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            mock_cls.side_effect = RuntimeError("PG down")
            r = client.get("/api/portal/chatops/actions")
            assert r.status_code == 200
            body = r.json()
            assert body["count"] == 0
            # Audit 2026-05-02 M5: error string is now bounded + carries
            # only a request id so the real exception ("PG down" with
            # full traceback) lands in the server log under the same id.
            err = body.get("error", "")
            assert err.startswith("internal error (id="), err
            assert "PG down" not in err


# ─────────────────────────────────────────────────────────────────────
# Resolve endpoint
# ─────────────────────────────────────────────────────────────────────


class TestChatopsResolve:
    def test_confirm_calls_chatactions_confirm(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            inst = mock_cls.return_value
            r = client.post(
                "/api/portal/chatops/actions/42/resolve",
                json={"verdict": "confirm", "actor": "alice", "reason": "ok"},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body == {"ok": True, "action_id": 42, "verdict": "confirm"}
            inst.confirm.assert_called_once()
            kwargs = inst.confirm.call_args.kwargs
            assert kwargs["resolved_by"] == "portal:admin:alice"
            assert kwargs["consumed_outcome"]["via"] == "portal"
            assert kwargs["consumed_outcome"]["reason"] == "ok"

    def test_deny_calls_chatactions_deny(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            inst = mock_cls.return_value
            r = client.post(
                "/api/portal/chatops/actions/7/resolve",
                json={"verdict": "deny"},
            )
            assert r.status_code == 200
            inst.deny.assert_called_once()
            assert inst.deny.call_args.kwargs["resolved_by"] == "portal:admin"

    def test_unknown_verdict_returns_400(self, client):
        r = client.post(
            "/api/portal/chatops/actions/1/resolve",
            json={"verdict": "shrug"},
        )
        assert r.status_code == 400

    def test_already_resolved_returns_409(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            inst = mock_cls.return_value
            inst.confirm.side_effect = RuntimeError("already resolved")
            r = client.post(
                "/api/portal/chatops/actions/1/resolve",
                json={"verdict": "confirm"},
            )
            assert r.status_code == 409

    def test_unknown_action_returns_404(self, client):
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            inst = mock_cls.return_value
            inst.confirm.side_effect = KeyError("action 99 not found")
            r = client.post(
                "/api/portal/chatops/actions/99/resolve",
                json={"verdict": "confirm"},
            )
            assert r.status_code == 404


# ─────────────────────────────────────────────────────────────────────
# Voice + photo intake
# ─────────────────────────────────────────────────────────────────────


class TestIntakeEndpoints:
    def test_voice_intake_returns_recent_jsons(self, client, project_root: Path):
        voice_dir = project_root / "data" / "research" / "voice_notes"
        (voice_dir / "2026-04-25T10.json").write_text(
            json.dumps(
                {
                    "transcript": "look at intangibles",
                    "kind": "factor",
                    "ticket_id": 99,
                }
            )
        )
        r = client.get("/api/portal/chatops/intake/voice")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 1
        item = body["items"][0]
        assert item["transcript"] == "look at intangibles"
        assert item["_filename"] == "2026-04-25T10.json"
        assert "_ts" in item

    def test_photo_intake_empty_dir_returns_zero(self, client):
        r = client.get("/api/portal/chatops/intake/photo")
        assert r.status_code == 200
        assert r.json() == {"items": [], "count": 0}

    def test_intake_skips_invalid_json(self, client, project_root: Path):
        voice_dir = project_root / "data" / "research" / "voice_notes"
        (voice_dir / "good.json").write_text(json.dumps({"k": "v"}))
        (voice_dir / "broken.json").write_text("not json {{{")
        r = client.get("/api/portal/chatops/intake/voice")
        assert r.status_code == 200
        assert r.json()["count"] == 1


# ─────────────────────────────────────────────────────────────────────
# Scraper catalog + latest scrape + run
# ─────────────────────────────────────────────────────────────────────


class TestScraperEndpoints:
    def test_scrapers_lists_registered_with_mtime(self, client, project_root: Path):
        # sec_8k_recent is the only registered scraper at the moment.
        scrape_dir = project_root / "data" / "research" / "scrape" / "sec_8k_recent"
        scrape_dir.mkdir(parents=True)
        f = scrape_dir / "2026-04-25T120000.md"
        f.write_text("# Scrape\n\nSome content")
        r = client.get("/api/portal/chatops/scrapers")
        assert r.status_code == 200
        names = {s["name"] for s in r.json()["scrapers"]}
        assert "sec_8k_recent" in names
        sec = next(s for s in r.json()["scrapers"] if s["name"] == "sec_8k_recent")
        assert sec["output_count"] == 1
        assert sec["latest_file"] == "2026-04-25T120000.md"
        assert sec["last_run_ts"] is not None

    def test_scrapers_with_no_outputs_reports_zero(self, client):
        r = client.get("/api/portal/chatops/scrapers")
        assert r.status_code == 200
        for s in r.json()["scrapers"]:
            if s["output_count"] == 0:
                assert s["last_run_ts"] is None

    def test_latest_scrape_returns_file_content(self, client, project_root: Path):
        scrape_dir = project_root / "data" / "research" / "scrape" / "sec_8k_recent"
        scrape_dir.mkdir(parents=True)
        (scrape_dir / "2026-04-25T120000.md").write_text("hello scrape body")
        r = client.get("/api/portal/chatops/scrapes/sec_8k_recent")
        assert r.status_code == 200
        body = r.json()
        assert body["source"] == "sec_8k_recent"
        assert "hello scrape body" in body["content"]

    def test_latest_scrape_404_when_dir_missing(self, client):
        r = client.get("/api/portal/chatops/scrapes/sec_8k_recent")
        assert r.status_code == 404

    def test_latest_scrape_rejects_path_traversal(self, client):
        r = client.get("/api/portal/chatops/scrapes/..%2Fevil")
        # Path-traversal name fails the regex / safe-name check.
        assert r.status_code in (400, 404)

    def test_run_invokes_scrape_source_and_publishes_event(self, client, project_root: Path):
        from sibyl.research.browser_scrapers.base import ScrapeResult

        with patch("sibyl.research.browser_scrapers.scrape_source") as mock_run:
            mock_run.return_value = ScrapeResult(
                source="sec_8k_recent",
                fetched_at="2026-04-25T00:00:00Z",
                status="ok",
                n_items=3,
                output_path="/tmp/x.md",
            )
            r = client.post("/api/portal/chatops/scrapers/sec_8k_recent/run")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["ok"] is True
            assert body["status"] == "ok"
            assert body["n_items"] == 3
            mock_run.assert_called_once_with("sec_8k_recent")

    def test_run_rate_limited_after_first_call(self, client):
        from sibyl.research.browser_scrapers.base import ScrapeResult

        with patch("sibyl.research.browser_scrapers.scrape_source") as mock_run:
            mock_run.return_value = ScrapeResult(
                source="sec_8k_recent",
                fetched_at="2026-04-25T00:00:00Z",
                status="ok",
            )
            r1 = client.post("/api/portal/chatops/scrapers/sec_8k_recent/run")
            assert r1.status_code == 200
            r2 = client.post("/api/portal/chatops/scrapers/sec_8k_recent/run")
            assert r2.status_code == 429
            assert "rate-limited" in r2.json().get("detail", "")

    def test_run_unknown_source_returns_404(self, client):
        r = client.post("/api/portal/chatops/scrapers/does_not_exist/run")
        assert r.status_code == 404


# ─────────────────────────────────────────────────────────────────────
# Daily digests
# ─────────────────────────────────────────────────────────────────────


class TestDigestEndpoint:
    def test_digests_returns_recent_files(self, client, project_root: Path):
        digest_dir = project_root / "data" / "llm_reports"
        (digest_dir / "operator_brief_2026-04-25.md").write_text("# Daily brief\n")
        (digest_dir / "operator_brief_2026-04-24.md").write_text("# Yesterday\n")
        # Non-matching file should be ignored
        (digest_dir / "noise.md").write_text("ignore me")
        r = client.get("/api/portal/chatops/digests")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 2
        names = {d["filename"] for d in body["digests"]}
        assert names == {
            "operator_brief_2026-04-25.md",
            "operator_brief_2026-04-24.md",
        }

    def test_digests_empty_dir_returns_zero(self, client):
        r = client.get("/api/portal/chatops/digests")
        assert r.status_code == 200
        assert r.json() == {"digests": [], "count": 0}


# ─────────────────────────────────────────────────────────────────────
# Event-bus fan-out
# ─────────────────────────────────────────────────────────────────────


class TestRoutineLog:
    """Phase 2 of the flywheel: portal endpoint that tails claude-routines logs."""

    def _seed_log(self, log_dir: Path, name: str, lines: list[str]) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / name).write_text("\n".join(lines) + "\n")

    def test_returns_empty_when_dir_missing(self, client, monkeypatch, tmp_path):
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(tmp_path / "missing"))
        r = client.get("/api/portal/chatops/routine-log")
        assert r.status_code == 200
        assert r.json()["logs"] == []
        assert r.json()["count"] == 0

    def test_parses_iso_timestamped_lines(self, client, monkeypatch, tmp_path):
        log_dir = tmp_path / "routines-logs"
        self._seed_log(
            log_dir,
            "11-research-digest-2026-04-26T12.log",
            [
                "[2026-04-26T12:00:01Z] starting digest",
                "[2026-04-26T12:00:05Z] delivered to telegram",
            ],
        )
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        r = client.get("/api/portal/chatops/routine-log?hours=24")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 2
        # Newest-first ordering
        assert data["logs"][0]["msg"] == "delivered to telegram"
        assert data["logs"][0]["ts"] == "2026-04-26T12:00:05Z"
        assert data["logs"][0]["routine"] == "11-research-digest"
        assert data["logs"][0]["level"] == "info"

    def test_routine_filter(self, client, monkeypatch, tmp_path):
        log_dir = tmp_path / "logs"
        self._seed_log(log_dir, "11-digest-2026-04-26T12.log", ["[2026-04-26T12:00:00Z] a"])
        self._seed_log(log_dir, "07-audit-2026-04-26T12.log", ["[2026-04-26T12:00:00Z] b"])
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        r = client.get("/api/portal/chatops/routine-log?routine=07-audit")
        assert r.status_code == 200
        names = {e["msg"] for e in r.json()["logs"]}
        assert names == {"b"}

    def test_level_filter_warn(self, client, monkeypatch, tmp_path):
        log_dir = tmp_path / "logs"
        self._seed_log(
            log_dir,
            "08-hypothesis-2026-04-26T12.log",
            [
                "[2026-04-26T12:00:00Z] normal info",
                "[2026-04-26T12:00:01Z] WARNING something off",
                "[2026-04-26T12:00:02Z] ERROR claude exited 1",
            ],
        )
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        r = client.get("/api/portal/chatops/routine-log?level=warn")
        body = r.json()
        assert r.status_code == 200
        assert body["count"] == 1
        assert body["logs"][0]["level"] == "warn"

    def test_level_filter_error(self, client, monkeypatch, tmp_path):
        log_dir = tmp_path / "logs"
        self._seed_log(
            log_dir,
            "08-hypothesis-2026-04-26T12.log",
            [
                "[2026-04-26T12:00:00Z] normal info",
                "[2026-04-26T12:00:01Z] WARNING something off",
                "[2026-04-26T12:00:02Z] ERROR claude exited 1",
            ],
        )
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        r = client.get("/api/portal/chatops/routine-log?level=error")
        body = r.json()
        assert body["count"] == 1
        assert body["logs"][0]["msg"].startswith("ERROR")

    def test_invalid_level_returns_422(self, client):
        r = client.get("/api/portal/chatops/routine-log?level=bogus")
        assert r.status_code == 422

    def test_unparseable_line_kept_with_null_ts(self, client, monkeypatch, tmp_path):
        log_dir = tmp_path / "logs"
        self._seed_log(
            log_dir,
            "06-online-eval-2026-04-26T12.log",
            ["plain line, no timestamp", "[2026-04-26T12:00:00Z] proper line"],
        )
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        r = client.get("/api/portal/chatops/routine-log")
        body = r.json()
        assert body["count"] == 2
        # Newest-first: the proper line is last in file, so first in result.
        assert body["logs"][0]["ts"] == "2026-04-26T12:00:00Z"
        # The unparseable line has ts=None.
        plain = [e for e in body["logs"] if e["ts"] is None]
        assert len(plain) == 1
        assert plain[0]["msg"] == "plain line, no timestamp"

    def test_limit_caps_results(self, client, monkeypatch, tmp_path):
        log_dir = tmp_path / "logs"
        # 30 lines, ask for limit=10
        self._seed_log(
            log_dir,
            "12-chatops-2026-04-26T12.log",
            [f"[2026-04-26T12:00:{i:02d}Z] msg{i}" for i in range(30)],
        )
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        r = client.get("/api/portal/chatops/routine-log?limit=10")
        assert r.json()["count"] == 10


class TestEventBusPublish:
    def test_resolve_publishes_chat_action_state_change(self, client):
        from sibyl.monitoring.portal_routes import get_event_bus

        bus = get_event_bus()
        with (
            patch.object(bus, "publish") as mock_publish,
            patch("sibyl.chat_ops.actions.ChatActions"),
        ):
            r = client.post(
                "/api/portal/chatops/actions/1/resolve",
                json={"verdict": "confirm"},
            )
            assert r.status_code == 200
            assert mock_publish.called
            event = mock_publish.call_args.args[0]
            assert event["event"] == "chat_action_state_change"
            assert event["action_id"] == 1
            assert event["verdict"] == "confirm"


# ─────────────────────────────────────────────────────────────────────
# Lessons endpoint (Phase 1 of the cross-side knowledge loop)
# ─────────────────────────────────────────────────────────────────────


class TestLessonsEndpoint:
    """GET /api/portal/lessons — surface the cross-side knowledge store."""

    def _fake_lesson(self, **overrides):
        from datetime import UTC, datetime

        lesson = MagicMock()
        lesson.id = overrides.get("id", 1)
        lesson.created_at = overrides.get("created_at", datetime(2026, 4, 26, tzinfo=UTC))
        lesson.source = overrides.get("source", "mac:claude-code")
        lesson.kind = overrides.get("kind", "session_debrief")
        lesson.domain = overrides.get("domain", "infra")
        lesson.summary = overrides.get("summary", "test lesson")
        lesson.detail = overrides.get("detail", {"k": "v"})
        lesson.links = overrides.get("links")
        lesson.confidence = overrides.get("confidence")
        lesson.superseded_by = overrides.get("superseded_by")
        lesson.to_dict.return_value = {
            "id": lesson.id,
            "source": lesson.source,
            "kind": lesson.kind,
            "domain": lesson.domain,
            "summary": lesson.summary,
            "detail": lesson.detail,
            "links": lesson.links,
            "confidence": lesson.confidence,
            "superseded_by": lesson.superseded_by,
            "created_at": lesson.created_at.isoformat(),
        }
        return lesson

    def test_returns_serialized_lessons(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.list_recent.return_value = [
                self._fake_lesson(id=1, kind="session_debrief"),
                self._fake_lesson(id=2, kind="anomaly", source="auto:anomaly_subscriber"),
            ]
            r = client.get("/api/portal/lessons")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["count"] == 2
            assert {row["id"] for row in body["lessons"]} == {1, 2}
            assert body["filters"]["days"] == 7
            inst.list_recent.assert_called_once()

    def test_kind_filter_passed_through(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.list_recent.return_value = []
            r = client.get("/api/portal/lessons?kind=anomaly&days=14")
            assert r.status_code == 200
            kwargs = inst.list_recent.call_args.kwargs
            assert kwargs["kinds"] == ["anomaly"]
            assert kwargs["days"] == 14

    def test_source_like_pattern_passed(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.list_recent.return_value = []
            r = client.get("/api/portal/lessons?source=gmk:%25")
            assert r.status_code == 200
            kwargs = inst.list_recent.call_args.kwargs
            # %25 URL-decodes to %
            assert kwargs["sources"] == ["gmk:%"]

    def test_domain_filter(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.list_recent.return_value = []
            r = client.get("/api/portal/lessons?domain=equities")
            assert r.status_code == 200
            kwargs = inst.list_recent.call_args.kwargs
            assert kwargs["domain"] == "equities"

    def test_invalid_kind_returns_400(self, client):
        # No need to mock — the validation happens before the store call
        r = client.get("/api/portal/lessons?kind=not_a_real_kind")
        assert r.status_code == 400
        assert "invalid kind" in r.json().get("detail", "")

    def test_days_out_of_range_returns_422(self, client):
        # FastAPI Query bound: days must be 1-180
        r = client.get("/api/portal/lessons?days=999")
        assert r.status_code == 422

    def test_db_failure_returns_empty_with_error(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            mock_cls.side_effect = RuntimeError("PG down")
            r = client.get("/api/portal/lessons")
            assert r.status_code == 200
            body = r.json()
            assert body["count"] == 0
            err = body.get("error", "")
            assert err.startswith("internal error (id="), err
            assert "PG down" not in err


class TestLessonsWriteEndpoint:
    """POST /api/portal/lessons — used by Mac session debrief hook."""

    def test_round_trip_returns_id(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.write.return_value = 4242
            r = client.post(
                "/api/portal/lessons",
                json={
                    "source": "mac:claude-code",
                    "kind": "session_debrief",
                    "summary": "session ended",
                    "detail": {"commits": 3},
                    "domain": "infra",
                    "links": {"session_id": "s-001"},
                },
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body == {"ok": True, "lesson_id": 4242}
            kwargs = inst.write.call_args.kwargs
            assert kwargs["source"] == "mac:claude-code"
            assert kwargs["kind"] == "session_debrief"
            assert kwargs["summary"] == "session ended"

    def test_missing_source_returns_400(self, client):
        r = client.post(
            "/api/portal/lessons",
            json={"kind": "session_debrief", "summary": "x"},
        )
        assert r.status_code == 400

    def test_invalid_kind_returns_400(self, client):
        r = client.post(
            "/api/portal/lessons",
            json={"source": "x", "kind": "not_real", "summary": "x"},
        )
        assert r.status_code == 400

    def test_missing_summary_returns_400(self, client):
        r = client.post(
            "/api/portal/lessons",
            json={"source": "x", "kind": "manual", "summary": ""},
        )
        assert r.status_code == 400

    def test_non_dict_detail_returns_400(self, client):
        r = client.post(
            "/api/portal/lessons",
            json={
                "source": "x",
                "kind": "manual",
                "summary": "x",
                "detail": "not a dict",
            },
        )
        assert r.status_code == 400

    def test_storevalueerror_returns_400(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.write.side_effect = ValueError("confidence must be in [0, 1]")
            r = client.post(
                "/api/portal/lessons",
                json={
                    "source": "x",
                    "kind": "manual",
                    "summary": "x",
                    "detail": {},
                    "confidence": 5.0,
                },
            )
            assert r.status_code == 400

    def test_db_failure_returns_ok_false(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.write.side_effect = RuntimeError("PG down")
            r = client.post(
                "/api/portal/lessons",
                json={
                    "source": "x",
                    "kind": "manual",
                    "summary": "x",
                    "detail": {},
                },
            )
            assert r.status_code == 200
            body = r.json()
            assert body["ok"] is False
            err = body.get("error", "")
            assert err.startswith("internal error (id="), err
            assert "PG down" not in err
