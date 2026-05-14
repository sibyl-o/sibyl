"""Dashboard freshness reader honors `.last_check` sidecar files.

Catches the 2026-05-14 follow-up: event-driven sparse sources
(uw_analysts, sec_8k, sec_13d, uw_insider) have rolling-window APIs
that drop individual tickers from the response when they have no
recent activity. The per-ticker parquet's mtime drifts past the
dashboard's freshness threshold even though the underlying ingest is
healthy and the cached data is still correct.

The fix: ingest writes a `.last_check` sidecar after each run; the
dashboard reader takes `max(canary_mtime, sidecar_mtime)`. This test
pins down both halves:

  1. Helper `_write_last_check_sidecar` writes a sidecar at the dir
     containing the expected JSON fields.
  2. Dashboard's `_data_freshness` correctly takes max of canary +
     sidecar mtimes.
  3. Backwards compat: no sidecar present → behavior unchanged
     (canary mtime is the truth).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration


def test_helper_writes_sidecar_with_expected_fields(tmp_path: Path) -> None:
    """`_write_last_check_sidecar` produces a JSON sidecar with the documented schema."""
    from sibyl.domains.equities.ingestion import _write_last_check_sidecar

    _write_last_check_sidecar(
        tmp_path,
        source="uw_analysts",
        universe_size=403,
        tickers_with_signals=53,
        global_records_seen=500,
    )

    sidecar = tmp_path / ".last_check"
    assert sidecar.is_file(), "sidecar was not created"

    payload = json.loads(sidecar.read_text())
    assert payload["source"] == "uw_analysts"
    assert payload["universe_size"] == 403
    assert payload["tickers_with_signals"] == 53
    assert payload["global_records_seen"] == 500
    # ISO timestamp; just sanity-check it parses
    from datetime import datetime

    parsed = datetime.fromisoformat(payload["checked_at"])
    assert parsed.tzinfo is not None, "checked_at must be tz-aware"


def test_helper_omits_optional_field_when_none(tmp_path: Path) -> None:
    """`global_records_seen=None` is not serialized — callers can omit it."""
    from sibyl.domains.equities.ingestion import _write_last_check_sidecar

    _write_last_check_sidecar(
        tmp_path,
        source="sec_8k",
        universe_size=403,
        tickers_with_signals=12,
        global_records_seen=None,
    )

    payload = json.loads((tmp_path / ".last_check").read_text())
    assert "global_records_seen" not in payload
    assert payload["source"] == "sec_8k"


def test_dashboard_reader_takes_max_of_canary_and_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When sidecar mtime > canary mtime, the reader reports sidecar's age.

    This is the core behavior: the parquet content is valid but old; the
    sidecar marks "I checked today". The panel should treat the source
    as fresh based on the check, not on the data's last update.
    """
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    # Build a fixture layout matching the production paths the reader expects.
    # We mimic the structure: project_root / "data" / "equities" / "uw_analysts" / "AAPL.parquet"
    project_root = tmp_path
    src_dir = project_root / "data" / "equities" / "uw_analysts"
    src_dir.mkdir(parents=True)

    # Per-ticker parquet from 2 days ago (older than the default 24h threshold)
    aapl = src_dir / "AAPL.parquet"
    aapl.write_bytes(b"fake parquet content")
    two_days_ago = time.time() - (2 * 86400)
    os.utime(aapl, (two_days_ago, two_days_ago))

    # Sidecar written "now" — ingest ran today, just no new ratings for AAPL
    sidecar = src_dir / ".last_check"
    sidecar.write_text(
        json.dumps({"checked_at": "2026-05-14T21:00:00+00:00", "source": "uw_analysts"})
    )
    # Sidecar mtime is now (set by write_text)

    reader = DashboardDataReader(project_root=project_root)

    # Monkeypatch _DATA_SOURCES so we test only our fixture entry, isolated
    # from the production list. Use the same display name + threshold the
    # production code uses for uw_analysts (24h).
    fake_sources = [("UW Analysts", "data/equities/uw_analysts/AAPL.parquet", 86400)]
    monkeypatch.setattr("sibyl.monitoring.ops_dashboard._DATA_SOURCES", fake_sources)

    result = reader.read_data_freshness()
    source = result["sources"][0]

    assert source["exists"] is True
    # Age must be < threshold because the sidecar (mtime ~ now) wins over the
    # stale AAPL.parquet mtime (2 days ago)
    assert source["age_s"] < 60, (
        f"age_s={source['age_s']} — sidecar should have made this fresh; "
        "reader may not be honoring the .last_check sidecar"
    )
    assert source["stale"] is False, "sidecar should have prevented stale flag"


def test_dashboard_reader_no_sidecar_falls_back_to_canary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backwards compat: no sidecar → just use canary mtime (or newest sibling)."""
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    src_dir = tmp_path / "data" / "equities" / "uw_analysts"
    src_dir.mkdir(parents=True)

    # Per-ticker parquet from 3 days ago
    aapl = src_dir / "AAPL.parquet"
    aapl.write_bytes(b"fake")
    three_days_ago = time.time() - (3 * 86400)
    os.utime(aapl, (three_days_ago, three_days_ago))

    # No sidecar — explicitly absent
    assert not (src_dir / ".last_check").exists()

    reader = DashboardDataReader(project_root=tmp_path)
    fake_sources = [("UW Analysts", "data/equities/uw_analysts/AAPL.parquet", 86400)]
    monkeypatch.setattr("sibyl.monitoring.ops_dashboard._DATA_SOURCES", fake_sources)

    result = reader.read_data_freshness()
    source = result["sources"][0]

    # Without a sidecar, the canary's 3-day mtime should win → stale
    assert source["age_s"] > 86400, f"age_s={source['age_s']} should reflect 3-day canary"
    assert source["stale"] is True


def test_dashboard_reader_sibling_max_still_works_with_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Newest-sibling logic (PR #80) still applies; sidecar is additive.

    If sibling tickers refreshed today AND a sidecar exists, both signals
    point to "fresh". Take the latest.
    """
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    src_dir = tmp_path / "data" / "equities" / "uw_analysts"
    src_dir.mkdir(parents=True)

    # Stale AAPL (5 days)
    aapl = src_dir / "AAPL.parquet"
    aapl.write_bytes(b"fake")
    five_days_ago = time.time() - (5 * 86400)
    os.utime(aapl, (five_days_ago, five_days_ago))

    # Fresh sibling (TOL refreshed an hour ago)
    tol = src_dir / "TOL.parquet"
    tol.write_bytes(b"fake")
    one_hour_ago = time.time() - 3600
    os.utime(tol, (one_hour_ago, one_hour_ago))

    # Plus a sidecar written 5 minutes ago
    sidecar = src_dir / ".last_check"
    sidecar.write_text("{}")
    five_min_ago = time.time() - 300
    os.utime(sidecar, (five_min_ago, five_min_ago))

    reader = DashboardDataReader(project_root=tmp_path)
    fake_sources = [("UW Analysts", "data/equities/uw_analysts/AAPL.parquet", 86400)]
    monkeypatch.setattr("sibyl.monitoring.ops_dashboard._DATA_SOURCES", fake_sources)

    result = reader.read_data_freshness()
    source = result["sources"][0]

    # Sidecar (5 min ago) is the most recent; reader should use that
    assert source["age_s"] < 600, (
        f"age_s={source['age_s']} — expected ~300s from sidecar, got something stale"
    )
    assert source["stale"] is False
