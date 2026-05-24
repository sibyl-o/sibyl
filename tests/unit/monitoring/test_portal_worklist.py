"""Tests for `/api/portal/worklist` — operator-facing dedup of anomaly
lessons.

Pin behavior after 2026-05-24 §1.5: the MLB empty-side bug fired one
anomaly subscriber call per failed settlement and produced 10+ near-
identical lessons in a minute. The pre-fix worklist appended one item
per lesson — operator saw 13 worklist rows for 1 logical problem.
Post-fix, the loop groups by `lesson.detail['dedup_key']` (already
written by `anomaly_to_ticket.py:366`).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

# ───────────────────── fixtures ──────────────────────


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

    app = create_app(project_root)
    return TestClient(app)


def _make_lesson(
    lid: int,
    *,
    dedup_key: str | None,
    minutes_ago: int = 5,
    summary: str = "settlement_loss → EXPLAIN (anomaly)",
):
    """Build a Lesson with the right shape for `LessonsStore.list_recent`."""
    from sibyl.learning.lessons import Lesson

    detail: dict[str, Any] = {"ticket_kind": "EXPLAIN"}
    if dedup_key is not None:
        detail["dedup_key"] = dedup_key
    return Lesson(
        id=lid,
        created_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        source="auto:anomaly_subscriber",
        kind="anomaly",
        domain="mlb",
        summary=summary,
        detail=detail,
        links={"ticket_id": 1000 + lid},
    )


# ───────────────────── tests ──────────────────────


def test_worklist_dedups_anomalies_by_dedup_key(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """5 lessons across 2 distinct dedup keys → 2 worklist anomaly rows.

    Regression guard for the MLB cascade pattern: same dedup_key wrote
    multiple lessons within the 1h worklist window pre-fix; operator
    saw N near-identical rows for 1 logical problem.
    """
    lessons = [
        _make_lesson(1, dedup_key="settlement_loss:KXMLB-A:2026-05-24"),
        _make_lesson(2, dedup_key="settlement_loss:KXMLB-A:2026-05-24"),
        _make_lesson(3, dedup_key="settlement_loss:KXMLB-A:2026-05-24"),
        _make_lesson(4, dedup_key="settlement_loss:KXMLB-B:2026-05-24"),
        _make_lesson(5, dedup_key="settlement_loss:KXMLB-B:2026-05-24"),
    ]

    class _FakeStore:
        def list_recent(self, *args: Any, **kwargs: Any):
            return lessons

    monkeypatch.setattr(
        "sibyl.learning.lessons.LessonsStore",
        lambda: _FakeStore(),
    )

    resp = client.get("/api/portal/worklist")
    assert resp.status_code == 200
    body = resp.json()
    anomaly_items = [i for i in body.get("items", []) if i.get("kind") == "anomaly"]
    assert len(anomaly_items) == 2, (
        f"expected 2 deduped rows (one per unique dedup_key), got "
        f"{len(anomaly_items)}: {anomaly_items}"
    )
    # First occurrence wins — lesson_id 1 + 4 are the kept rows.
    kept_ids = {i["lesson_id"] for i in anomaly_items}
    assert kept_ids == {1, 4}
    kept_keys = {i["dedup_key"] for i in anomaly_items}
    assert kept_keys == {
        "settlement_loss:KXMLB-A:2026-05-24",
        "settlement_loss:KXMLB-B:2026-05-24",
    }


def test_worklist_keeps_lessons_without_dedup_key(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """Older lessons (pre-PR #377) may not carry dedup_key in detail.
    Those should still render — best to show than silently swallow.
    """
    lessons = [
        _make_lesson(10, dedup_key=None),
        _make_lesson(11, dedup_key=None),
        _make_lesson(12, dedup_key="settlement_loss:KXMLB-X:2026-05-24"),
    ]

    class _FakeStore:
        def list_recent(self, *args: Any, **kwargs: Any):
            return lessons

    monkeypatch.setattr(
        "sibyl.learning.lessons.LessonsStore",
        lambda: _FakeStore(),
    )

    resp = client.get("/api/portal/worklist")
    assert resp.status_code == 200
    body = resp.json()
    anomaly_items = [i for i in body.get("items", []) if i.get("kind") == "anomaly"]
    # Both keyless rows + the single keyed row = 3.
    assert len(anomaly_items) == 3
    keyless = [i for i in anomaly_items if i.get("dedup_key") is None]
    assert len(keyless) == 2


def test_worklist_outside_window_filtered_before_dedup(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lessons older than 1h must be filtered before contributing to
    the `seen_dedup_keys` set — otherwise a stale duplicate would shadow
    a fresh first occurrence.
    """
    fresh_lesson = _make_lesson(
        20,
        dedup_key="settlement_loss:KXMLB-Y:2026-05-24",
        minutes_ago=5,
    )
    stale_lesson = _make_lesson(
        21,
        dedup_key="settlement_loss:KXMLB-Y:2026-05-24",
        minutes_ago=120,  # 2h old — outside the 1h window
    )
    # Stale appears first in the list (mimics ORDER BY created_at DESC
    # NOT — what list_recent currently returns is newest-first; we
    # invert here to verify the cutoff filter applies before dedup).
    lessons = [stale_lesson, fresh_lesson]

    class _FakeStore:
        def list_recent(self, *args: Any, **kwargs: Any):
            return lessons

    monkeypatch.setattr(
        "sibyl.learning.lessons.LessonsStore",
        lambda: _FakeStore(),
    )

    resp = client.get("/api/portal/worklist")
    assert resp.status_code == 200
    body = resp.json()
    anomaly_items = [i for i in body.get("items", []) if i.get("kind") == "anomaly"]
    assert len(anomaly_items) == 1
    assert anomaly_items[0]["lesson_id"] == 20
