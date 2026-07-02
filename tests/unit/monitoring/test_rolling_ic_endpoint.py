"""Tests for `/api/portal/rolling-ic` (Batch 3e).

Surfaces the per-domain rolling Rank IC needed to watch ADR-002's
revisit trigger ("rolling Rank IC < 0.08 for 2 quarters"). The
endpoint reads `festina_composite_stats` for equities and reports
``not_tracked`` honestly for other domains that don't persist a
rolling series yet.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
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


def _patched_db(monkeypatch: pytest.MonkeyPatch, rows: list[tuple[Any, ...]]) -> None:
    """Stub `sibyl.db.get_db()` so the endpoint's PG read returns `rows`
    without needing a live database. The mock implements the minimal
    context-manager shape the endpoint uses.
    """
    cursor = MagicMock()
    cursor.execute = MagicMock()
    cursor.fetchall = MagicMock(return_value=rows)
    conn = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    db = MagicMock()
    db.get_connection.return_value.__enter__ = MagicMock(return_value=conn)
    db.get_connection.return_value.__exit__ = MagicMock(return_value=False)
    monkeypatch.setattr("sibyl.db.get_db", lambda: db)


# ───────────────────── tests ──────────────────────


def test_equities_series_returned_when_pg_returns_rows(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    rows = [
        (now - timedelta(days=180), 0.15),
        (now - timedelta(days=120), 0.12),
        (now - timedelta(days=60), 0.09),
        (now - timedelta(days=10), 0.07),
    ]
    _patched_db(monkeypatch, rows)

    resp = client.get("/api/portal/rolling-ic?days=365")
    assert resp.status_code == 200
    body = resp.json()
    eq = body["domains"]["equities"]
    assert eq["status"] == "ok"
    assert eq["n_points"] == 4
    assert eq["latest_rank_ic"] == pytest.approx(0.07)
    # 0.07 is below the 0.08 trigger → flagged.
    assert eq["below_trigger_now"] is True
    # Only the last point (0.07) is below trigger; 0.09 is above.
    assert eq["below_trigger_runs"] == 1


def test_other_domains_report_not_tracked(client, monkeypatch: pytest.MonkeyPatch) -> None:
    _patched_db(monkeypatch, [])
    resp = client.get("/api/portal/rolling-ic")
    body = resp.json()
    for d in ("crypto", "nfl", "mlb", "nhl", "weather", "economics", "futures"):
        assert body["domains"][d]["status"] == "not_tracked"
        assert body["domains"][d]["series"] == []


def test_other_domains_pick_up_jsonl_sidecar_when_present(
    client, project_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard for the 2026-05-25 follow-up — once a per-domain
    settlement consumer starts appending to `data/<domain>/rolling_ic.jsonl`,
    the endpoint must surface that series instead of returning `not_tracked`.
    Locks the read contract before any writer ships.
    """
    import json as _json
    from datetime import UTC, datetime, timedelta

    _patched_db(monkeypatch, [])
    crypto_dir = project_root / "data" / "crypto"
    crypto_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    rows = [
        {"computed_at": (now - timedelta(days=10)).isoformat(), "rank_ic": 0.05},
        {"computed_at": (now - timedelta(days=5)).isoformat(), "rank_ic": 0.10},
        {"computed_at": (now - timedelta(days=1)).isoformat(), "rank_ic": 0.07},
        # Past-window row must be filtered out by the `days` query window.
        {"computed_at": (now - timedelta(days=500)).isoformat(), "rank_ic": 0.20},
    ]
    sidecar = crypto_dir / "rolling_ic.jsonl"
    sidecar.write_text("\n".join(_json.dumps(r) for r in rows) + "\n")

    resp = client.get("/api/portal/rolling-ic?days=365")
    crypto = resp.json()["domains"]["crypto"]
    assert crypto["status"] == "ok"
    # Out-of-window row filtered.
    assert crypto["n_points"] == 3
    assert crypto["latest_rank_ic"] == pytest.approx(0.07)
    # Below 0.08: rows with ic=0.05 and ic=0.07 → 2 below.
    assert crypto["below_trigger_runs"] == 2
    assert crypto["below_trigger_now"] is True
    # Other domains without a sidecar still report not_tracked.
    assert resp.json()["domains"]["nfl"]["status"] == "not_tracked"


def test_crypto_rps_sidecar_surfaced_on_own_orientation(
    client, project_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-021 PR-3a: a crypto sidecar with ``metric_kind='rps'`` flips the panel
    from not_tracked → live, surfaced as RPS (lower=better) on its OWN orientation
    — NOT plotted on the rank_ic axis, and with no ADR-002 IC trigger applied."""
    import json as _json
    from datetime import UTC, datetime, timedelta

    _patched_db(monkeypatch, [])
    crypto_dir = project_root / "data" / "crypto"
    crypto_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    rows = [
        {
            "computed_at": (now - timedelta(days=3)).isoformat(),
            "metric_kind": "rps",
            "rps": 0.12,
            "rank_ic": None,
            "n_observations": 5,
        },
        {
            "computed_at": (now - timedelta(days=1)).isoformat(),
            "metric_kind": "rps",
            "rps": 0.065,
            "rank_ic": None,
            "n_observations": 7,
            "n_incomplete_events": 2,  # void-exclusion measured
        },
    ]
    (crypto_dir / "rolling_ic.jsonl").write_text("\n".join(_json.dumps(r) for r in rows) + "\n")

    resp = client.get("/api/portal/rolling-ic?days=365")
    crypto = resp.json()["domains"]["crypto"]
    assert crypto["status"] == "ok"
    assert crypto["metric"] == "rps"
    assert crypto["orientation"] == "lower_is_better"
    assert crypto["latest_rps"] == pytest.approx(0.065)
    assert crypto["n_points"] == 2
    # Void-exclusion count surfaced from the latest sidecar line (measured, not silent).
    assert crypto["latest_n_incomplete_events"] == 2
    # RPS series carries `rps`, NOT `rank_ic` (must not be plotted on the IC axis).
    assert crypto["series"][-1]["rps"] == pytest.approx(0.065)
    assert crypto["series"][-1]["metric_kind"] == "rps"
    # The ADR-002 IC trigger does not apply to RPS.
    assert crypto["below_trigger_now"] is None
    assert crypto["latest_rank_ic"] is None


def test_other_domains_corrupt_sidecar_lines_skipped(
    client, project_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corrupt JSONL lines must be skipped, not crash the endpoint."""
    import json as _json
    from datetime import UTC, datetime

    _patched_db(monkeypatch, [])
    nfl_dir = project_root / "data" / "nfl"
    nfl_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    body = "\n".join(
        [
            _json.dumps({"computed_at": now.isoformat(), "rank_ic": 0.12}),
            "{not json",
            _json.dumps({"computed_at": now.isoformat(), "rank_ic": 0.13}),
            # Row missing rank_ic — skipped.
            _json.dumps({"computed_at": now.isoformat()}),
        ]
    )
    (nfl_dir / "rolling_ic.jsonl").write_text(body + "\n")

    resp = client.get("/api/portal/rolling-ic")
    nfl = resp.json()["domains"]["nfl"]
    assert nfl["status"] == "ok"
    assert nfl["n_points"] == 2


def test_new_domain_sidecar_auto_detected_without_code_edits(
    client, project_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-07-02 un-hardcode: a NEW domain's ``data/<domain>/rolling_ic.jsonl``
    (options/commodity series land Jul 4/7) must appear in the response with
    ZERO further code edits — the endpoint globs the data dir instead of
    hardcoding the writer list. Baseline domains keep their honest
    ``not_tracked`` placeholder."""
    import json as _json
    from datetime import UTC, datetime, timedelta

    _patched_db(monkeypatch, [])
    now = datetime.now(UTC)
    for new_domain, ic in (("options", 0.11), ("commodity", 0.09)):
        d_dir = project_root / "data" / new_domain
        d_dir.mkdir(parents=True, exist_ok=True)
        (d_dir / "rolling_ic.jsonl").write_text(
            _json.dumps({"computed_at": (now - timedelta(days=1)).isoformat(), "rank_ic": ic})
            + "\n"
        )

    resp = client.get("/api/portal/rolling-ic?days=365")
    assert resp.status_code == 200
    domains = resp.json()["domains"]
    assert domains["options"]["status"] == "ok"
    assert domains["options"]["latest_rank_ic"] == pytest.approx(0.11)
    assert domains["commodity"]["status"] == "ok"
    assert domains["commodity"]["latest_rank_ic"] == pytest.approx(0.09)
    # Baseline domains without a sidecar keep the honest placeholder.
    assert domains["nfl"]["status"] == "not_tracked"


def test_equities_sidecar_ignored_db_path_wins(
    client, project_root, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An equities sidecar must NOT shadow the canonical DB-backed series."""
    import json as _json
    from datetime import UTC, datetime

    _patched_db(monkeypatch, [])
    eq_dir = project_root / "data" / "equities"
    eq_dir.mkdir(parents=True, exist_ok=True)
    (eq_dir / "rolling_ic.jsonl").write_text(
        _json.dumps({"computed_at": datetime.now(UTC).isoformat(), "rank_ic": 0.99}) + "\n"
    )

    resp = client.get("/api/portal/rolling-ic")
    eq = resp.json()["domains"]["equities"]
    # DB path (empty in this test) — the 0.99 sidecar row never leaks in.
    assert eq["status"] == "no_data"
    assert eq["series"] == []


def test_adr_002_trigger_constant_in_response(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """The 0.08 ADR-002 trigger is part of the response payload so the
    front-end never hardcodes it. Locks the contract for the alpha-health
    widget that renders the threshold line.
    """
    _patched_db(monkeypatch, [])
    resp = client.get("/api/portal/rolling-ic")
    body = resp.json()
    assert body["adr_002_trigger"] == pytest.approx(0.08)
    assert body["benchmark"] == "SPY"


def test_above_trigger_flagged_correctly(client, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    rows = [
        (now - timedelta(days=90), 0.13),
        (now - timedelta(days=30), 0.14),
        (now - timedelta(days=1), 0.15),
    ]
    _patched_db(monkeypatch, rows)
    resp = client.get("/api/portal/rolling-ic")
    eq = resp.json()["domains"]["equities"]
    assert eq["latest_rank_ic"] == pytest.approx(0.15)
    assert eq["below_trigger_now"] is False
    assert eq["below_trigger_runs"] == 0


def test_no_pg_data_yields_no_data_status(client, monkeypatch: pytest.MonkeyPatch) -> None:
    _patched_db(monkeypatch, [])
    resp = client.get("/api/portal/rolling-ic")
    eq = resp.json()["domains"]["equities"]
    assert eq["status"] == "no_data"
    assert eq["series"] == []
    assert eq["latest_rank_ic"] is None
