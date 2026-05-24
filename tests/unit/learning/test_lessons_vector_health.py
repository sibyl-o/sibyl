"""Tests for lessons_vector.health_check — embedding/LanceDB staleness signal.

The MCP tool ``sibyl_lessons_search`` and the portal endpoint
``/api/portal/lessons/embeddings_status`` both surface this so callers
can distinguish "no matches" from "search layer degraded". These tests
exercise the five terminal statuses by patching the dependencies.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from sibyl.learning import lessons_vector


def _ok_probe_response() -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"embedding": [0.1] * lessons_vector.EMBED_DIMS}
    return resp


def test_health_check_embed_down_on_http_error() -> None:
    with patch("sibyl.learning.lessons_vector.httpx.post") as mock_post:
        mock_post.side_effect = httpx.ConnectError("connection refused")
        result = lessons_vector.health_check()
    assert result["status"] == "embed_down"
    assert "embed probe failed" in result["detail"]
    assert result["embed_url"] == lessons_vector.EMBED_URL


def test_health_check_embed_down_on_shape_mismatch() -> None:
    with patch("sibyl.learning.lessons_vector.httpx.post") as mock_post:
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"embedding": [0.1, 0.2, 0.3]}  # wrong dims
        mock_post.return_value = resp
        result = lessons_vector.health_check()
    assert result["status"] == "embed_down"
    assert "shape mismatch" in result["detail"]


def test_health_check_lancedb_missing_when_open_fails() -> None:
    with (
        patch("sibyl.learning.lessons_vector.httpx.post", return_value=_ok_probe_response()),
        patch("sibyl.learning.lessons_vector._open_table", return_value=None),
    ):
        result = lessons_vector.health_check()
    assert result["status"] == "lancedb_missing"


def test_health_check_empty_when_table_has_no_rows() -> None:
    table = MagicMock()
    table.count_rows.return_value = 0
    with (
        patch("sibyl.learning.lessons_vector.httpx.post", return_value=_ok_probe_response()),
        patch("sibyl.learning.lessons_vector._open_table", return_value=table),
    ):
        result = lessons_vector.health_check()
    assert result["status"] == "empty"
    assert result["n_rows"] == 0


def _mock_table_with_rows(count: int, created_at_values: list[str]) -> MagicMock:
    """Build a mocked LanceDB table whose `search().select().limit().to_pandas()`
    returns a DataFrame with the given timestamps.

    The pandas-side max() is what `health_check` uses to find the newest
    indexed row (so the test exercises the real ordering path, not a
    "first-row-wins" mock that hid the unordered-scan bug pre-fix).
    """
    import pandas as pd

    table = MagicMock()
    table.count_rows.return_value = count
    search_chain = MagicMock()
    search_chain.select.return_value = search_chain
    search_chain.limit.return_value = search_chain
    search_chain.to_pandas.return_value = pd.DataFrame({"created_at": created_at_values})
    table.search.return_value = search_chain
    return table


def test_health_check_ok_when_recent_rows_present() -> None:
    from datetime import UTC, datetime

    table = _mock_table_with_rows(42, [datetime.now(UTC).isoformat()])
    with (
        patch("sibyl.learning.lessons_vector.httpx.post", return_value=_ok_probe_response()),
        patch("sibyl.learning.lessons_vector._open_table", return_value=table),
    ):
        result = lessons_vector.health_check()
    assert result["status"] == "ok"
    assert result["n_rows"] == 42
    assert result["last_indexed_at"] is not None


def test_health_check_stale_when_newest_row_too_old() -> None:
    from datetime import UTC, datetime, timedelta

    old_ts = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    table = _mock_table_with_rows(5, [old_ts])
    with (
        patch("sibyl.learning.lessons_vector.httpx.post", return_value=_ok_probe_response()),
        patch("sibyl.learning.lessons_vector._open_table", return_value=table),
    ):
        result = lessons_vector.health_check()
    assert result["status"] == "stale"
    assert "threshold" in result["detail"]


def test_health_check_picks_newest_when_rows_are_unordered() -> None:
    """Regression guard for the bug shipped in PR #377.

    LanceDB's `.search()` without a query vector returns rows in
    physical layout order, NOT timestamp order. The original health
    probe called `.limit(1).to_list()` and grabbed whichever row
    LanceDB returned first — which on gmk with 3,455 indexed lessons
    was a 21-day-old row, reporting `status=stale` even right after a
    fresh backfill.

    The fix loads the full `created_at` projection into pandas and
    takes `.max()` on the column. This test inserts timestamps
    out-of-order to verify the newest one wins regardless of physical
    layout.
    """
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    # Insert in reverse-chronological-but-still-shuffled order; only
    # the `max` (which is `now - 1h`) should determine the status.
    rows = [
        (now - timedelta(days=30)).isoformat(),  # old (would falsely fail-stale)
        (now - timedelta(hours=1)).isoformat(),  # newest — must win
        (now - timedelta(days=10)).isoformat(),  # middle
    ]
    table = _mock_table_with_rows(len(rows), rows)
    with (
        patch("sibyl.learning.lessons_vector.httpx.post", return_value=_ok_probe_response()),
        patch("sibyl.learning.lessons_vector._open_table", return_value=table),
    ):
        result = lessons_vector.health_check()
    assert result["status"] == "ok", (
        f"newest row is 1h old, must report ok — got {result['status']!r} "
        f"with last_indexed_at={result['last_indexed_at']!r}. Regression: "
        f"health_check() may have reverted to unordered scan."
    )
    assert result["last_indexed_at"] == rows[1]


def test_health_check_includes_metadata() -> None:
    with patch("sibyl.learning.lessons_vector.httpx.post") as mock_post:
        mock_post.side_effect = httpx.ConnectError("down")
        result = lessons_vector.health_check()
    # Regardless of status, the metadata block should always be present.
    assert "checked_at" in result
    assert "embed_url" in result
    assert "embed_model" in result
    assert "stale_after_seconds" in result


@pytest.mark.parametrize("status", ["ok", "embed_down", "lancedb_missing", "empty", "stale"])
def test_health_check_status_in_enum(status: str) -> None:
    """Document the five-terminal-status contract callers rely on."""
    assert status in {"ok", "embed_down", "lancedb_missing", "empty", "stale"}
