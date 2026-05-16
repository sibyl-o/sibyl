"""Tests for sibyl.auditing.checks.festina (Phase B #1, audit FE1).

Mocks the artifact paths via env override + tmp_path so the test
matrix runs deterministically regardless of whether the live host has
real festina sources.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.auditing.checks.festina import (
    _OCAML_FED_SOURCES,
    _SOURCE_THRESHOLDS_S,
    _artifact_path,
    check_festina_source_freshness,
)

_FRESH_NOW = datetime.now(UTC).isoformat()
_STALE_8D = (datetime.now(UTC) - timedelta(days=8)).isoformat()
_FRESH_12H = (datetime.now(UTC) - timedelta(hours=12)).isoformat()
_STALE_30H = (datetime.now(UTC) - timedelta(hours=30)).isoformat()


def _write_artifact(path: Path, *, as_of: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"source": "stub", "scores": {"AAPL": 1.0}}
    if as_of is not None:
        payload["as_of"] = as_of
    path.write_text(json.dumps(payload))


def test_artifact_path_routes_ocaml_vs_bucket_a(monkeypatch, tmp_path: Path) -> None:
    """OCaml-fed go to IPC dir; everything else under data/festina/."""
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))

    p_vol = _artifact_path("vol_term")
    assert p_vol.name == "vol_term.json"
    assert "ipc" in str(p_vol)

    p_dp = _artifact_path("dark_pool")
    assert p_dp.name == "dark_pool.json"
    assert "data/festina" in str(p_dp).replace("\\", "/")


def test_check_emits_one_finding_per_source(tmp_path: Path, monkeypatch) -> None:
    """Each entry in DEFAULT_WEIGHTS produces one Finding."""
    # Force off-host import path: the festina package imports without
    # any artifacts on disk, so all findings will be 'missing' WARN.
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))
    monkeypatch.chdir(tmp_path)

    from sibyl.trading.festina import DEFAULT_WEIGHTS

    findings = check_festina_source_freshness()
    assert len(findings) == len(DEFAULT_WEIGHTS), (
        f"expected one finding per source, got {len(findings)} for {len(DEFAULT_WEIGHTS)} sources"
    )


def test_missing_artifact_is_warn(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))
    monkeypatch.chdir(tmp_path)
    findings = check_festina_source_freshness()

    vol_term = next(f for f in findings if f.detail.get("source") == "vol_term")
    assert vol_term.severity == "warn"
    assert vol_term.ok is False
    assert "missing" in vol_term.summary
    assert vol_term.detail["artifact_present"] is False


def test_fresh_bucket_a_artifact_is_info(tmp_path: Path, monkeypatch) -> None:
    """A 12h-old dark_pool artifact (under 24h threshold) is INFO."""
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))
    monkeypatch.chdir(tmp_path)
    _write_artifact(tmp_path / "data" / "festina" / "dark_pool.json", as_of=_FRESH_12H)

    findings = check_festina_source_freshness()
    dark_pool = next(f for f in findings if f.detail.get("source") == "dark_pool")
    assert dark_pool.severity == "info"
    assert dark_pool.ok is True
    assert dark_pool.detail["age_seconds"] < 86400


def test_stale_uw_artifact_over_24h_is_warn(tmp_path: Path, monkeypatch) -> None:
    """A 30h-old dark_pool (24h threshold) trips WARN."""
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))
    monkeypatch.chdir(tmp_path)
    _write_artifact(tmp_path / "data" / "festina" / "dark_pool.json", as_of=_STALE_30H)

    findings = check_festina_source_freshness()
    dark_pool = next(f for f in findings if f.detail.get("source") == "dark_pool")
    assert dark_pool.severity == "warn"
    assert dark_pool.ok is False
    assert "stale" in dark_pool.summary
    assert dark_pool.detail["age_seconds"] > 86400


def test_fresh_weekly_artifact_is_info(tmp_path: Path, monkeypatch) -> None:
    """equities_v7 has a 7d threshold; an 8d-old file IS stale."""
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))
    monkeypatch.chdir(tmp_path)
    _write_artifact(tmp_path / "data" / "festina" / "equities_v7.json", as_of=_STALE_8D)

    findings = check_festina_source_freshness()
    eq = next(f for f in findings if f.detail.get("source") == "equities_v7")
    assert eq.severity == "warn"
    assert eq.detail["age_seconds"] > _SOURCE_THRESHOLDS_S["equities_v7"]


def test_malformed_artifact_is_warn(tmp_path: Path, monkeypatch) -> None:
    """Missing as_of field → WARN with malformed reason."""
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))
    monkeypatch.chdir(tmp_path)
    art = tmp_path / "data" / "festina" / "dark_pool.json"
    art.parent.mkdir(parents=True)
    art.write_text(json.dumps({"source": "stub", "scores": {}}))

    findings = check_festina_source_freshness()
    dark_pool = next(f for f in findings if f.detail.get("source") == "dark_pool")
    assert dark_pool.severity == "warn"
    assert "malformed" in dark_pool.summary
    assert "missing 'as_of'" in dark_pool.detail["fail_reason"]


def test_corrupt_json_artifact_is_warn(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))
    monkeypatch.chdir(tmp_path)
    art = tmp_path / "data" / "festina" / "dark_pool.json"
    art.parent.mkdir(parents=True)
    art.write_text("{not json")

    findings = check_festina_source_freshness()
    dark_pool = next(f for f in findings if f.detail.get("source") == "dark_pool")
    assert dark_pool.severity == "warn"
    assert "malformed" in dark_pool.summary
    assert "unreadable" in dark_pool.detail["fail_reason"]


def test_ocaml_fed_uses_ipc_base_dir(tmp_path: Path, monkeypatch) -> None:
    """OCaml-fed source artifacts are read from $IPC_BASE_DIR."""
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path / "ipc"))
    monkeypatch.chdir(tmp_path)
    _write_artifact(tmp_path / "ipc" / "vol_term.json", as_of=_FRESH_12H)

    findings = check_festina_source_freshness()
    vol_term = next(f for f in findings if f.detail.get("source") == "vol_term")
    assert vol_term.severity == "info"


def test_festina_import_failure_is_info_not_block(monkeypatch) -> None:
    """If festina package fails to import, return INFO-OK so the audit
    framework doesn't escalate an environment problem to a code finding.
    """
    import sibyl.auditing.checks.festina as fest_check

    def boom_import():
        raise ImportError("simulated off-host")

    # Patch the lazy-import inside check_festina_source_freshness by
    # replacing the festina module entry in sys.modules.
    import sys

    sentinel = object()

    class _BoomOnAttr:
        def __getattr__(self, name):
            if name == "DEFAULT_WEIGHTS":
                raise ImportError("simulated off-host")
            return sentinel

    monkeypatch.setitem(sys.modules, "sibyl.trading.festina", _BoomOnAttr())

    findings = fest_check.check_festina_source_freshness()
    assert len(findings) == 1
    assert findings[0].severity == "info"
    assert findings[0].ok is True
    assert "import failed" in findings[0].summary


def test_ocaml_fed_constant_matches_threshold_keys() -> None:
    """OCAML_FED_SOURCES must all have explicit thresholds set."""
    for src in _OCAML_FED_SOURCES:
        assert src in _SOURCE_THRESHOLDS_S, f"{src} missing from thresholds dict"
