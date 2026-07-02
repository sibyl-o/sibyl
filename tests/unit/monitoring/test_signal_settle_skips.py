"""Signal-settle skip counters: checkpoint piggyback → measurement-health read.

``LiveTrader._signal_settle_skips`` is an in-process dict in the TRADER
processes; the portal is a separate process. The counters cross via the
paper-state checkpoint (``PnLTracker.save_checkpoint(signal_settle_skips=…)``)
— the same file the dashboard already reads — and
``measurement_health.collect_signal_settle_skips`` reads them back. These
tests pin the write side, the read side, and the endpoint section, all
fail-soft.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.monitoring.measurement_health import collect_signal_settle_skips
from sibyl.monitoring.pnl_tracker import PnLTracker

# ── write side: checkpoint piggyback ─────────────────────────────────────────


def test_save_checkpoint_persists_skip_counters(tmp_path: Path) -> None:
    tracker = PnLTracker(initial_equity_cents=100_000)
    ckpt = tmp_path / "paper_nfl_state.json"
    tracker.save_checkpoint(ckpt, signal_settle_skips={"no_settler_or_bus": 7})
    raw = json.loads(ckpt.read_text())
    assert raw["signal_settle_skips"] == {"no_settler_or_bus": 7}


def test_save_checkpoint_omits_key_when_absent_or_empty(tmp_path: Path) -> None:
    tracker = PnLTracker(initial_equity_cents=100_000)
    ckpt = tmp_path / "paper_nfl_state.json"
    tracker.save_checkpoint(ckpt)
    assert "signal_settle_skips" not in json.loads(ckpt.read_text())
    tracker.save_checkpoint(ckpt, signal_settle_skips={})
    assert "signal_settle_skips" not in json.loads(ckpt.read_text())


def test_checkpoint_with_skips_still_restores(tmp_path: Path) -> None:
    """The observability block must not break crash recovery."""
    tracker = PnLTracker(initial_equity_cents=100_000)
    ckpt = tmp_path / "paper_nfl_state.json"
    tracker.save_checkpoint(ckpt, signal_settle_skips={"empty_domains": 3})
    restored = PnLTracker.from_checkpoint(ckpt)
    assert restored.total_equity_cents == tracker.total_equity_cents


# ── read side: cross-process collection ──────────────────────────────────────


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    return tmp_path


def _write_state(project_root: Path, name: str, payload: dict) -> None:
    (project_root / "data" / name).write_text(json.dumps(payload))


def test_collect_reads_both_checkpoint_stem_conventions(project_root: Path) -> None:
    # paper_<domain>_state.json (sports/futures) + paper_state_<label>.json (crypto).
    _write_state(
        project_root,
        "paper_nfl_state.json",
        {"cash_cents": 1, "signal_settle_skips": {"no_settler_or_bus": 4}},
    )
    _write_state(
        project_root,
        "paper_state_v16.json",
        {"cash_cents": 1, "signal_settle_skips": {"empty_domains": 2, "no_settler_or_bus": 1}},
    )
    out = collect_signal_settle_skips(project_root)
    assert out["total"] == 7
    assert out["by_reason"] == {"no_settler_or_bus": 5, "empty_domains": 2}
    files = {b["file"] for b in out["books"]}
    assert files == {"paper_nfl_state.json", "paper_state_v16.json"}


def test_collect_skips_books_without_counters_and_corrupt_files(project_root: Path) -> None:
    # Pre-counter checkpoint (no key), corrupt file, and non-dict counter value —
    # all skipped, never raised.
    _write_state(project_root, "paper_mlb_state.json", {"cash_cents": 1})
    (project_root / "data" / "paper_nhl_state.json").write_text("{not json")
    _write_state(project_root, "paper_futures_state.json", {"signal_settle_skips": "not-a-dict"})
    _write_state(
        project_root,
        "paper_nfl_state.json",
        {"signal_settle_skips": {"no_settler_or_bus": 2, "bad": "NaN-ish"}},
    )
    out = collect_signal_settle_skips(project_root)
    # Only the one good counter dict survives; the un-coercible reason is dropped.
    assert out["books"] == [{"file": "paper_nfl_state.json", "skips": {"no_settler_or_bus": 2}}]
    assert out["total"] == 2


def test_collect_missing_data_dir_renders_empty(tmp_path: Path) -> None:
    out = collect_signal_settle_skips(tmp_path)  # no data/ at all
    assert out == {"books": [], "by_reason": {}, "total": 0}


# ── endpoint: measurement-health section ─────────────────────────────────────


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
    # No DB → the DB-derived report degrades; the skip section must still fill.
    monkeypatch.setattr("sibyl.monitoring.measurement_health._get_db", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import _reset_halt_rate_limit, reset_event_bus

    reset_event_bus()
    _reset_halt_rate_limit()
    return TestClient(create_app(project_root))


def test_measurement_health_carries_skip_section(client, project_root: Path) -> None:
    _write_state(
        project_root,
        "paper_weather_ensemble_state.json",
        {"cash_cents": 1, "signal_settle_skips": {"no_settler_or_bus": 9}},
    )
    r = client.get("/api/portal/measurement-health")
    assert r.status_code == 200
    body = r.json()
    # DB-degraded report still renders…
    assert body["degraded"] is True
    # …and the cross-process skip counters ride along.
    sss = body["signal_settle_skips"]
    assert sss["total"] == 9
    assert sss["by_reason"] == {"no_settler_or_bus": 9}
    assert sss["books"][0]["file"] == "paper_weather_ensemble_state.json"


def test_measurement_health_skip_section_fail_soft(client, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_root):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr("sibyl.monitoring.measurement_health.collect_signal_settle_skips", _boom)
    r = client.get("/api/portal/measurement-health")
    assert r.status_code == 200
    sss = r.json()["signal_settle_skips"]
    assert sss["books"] == []
    assert sss["total"] == 0
    assert "error" in sss
