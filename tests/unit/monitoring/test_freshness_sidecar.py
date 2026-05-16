"""Tests for sibyl.monitoring.freshness_sidecar (Phase B #21).

Exercises both the writer (extracted from `equities/ingestion.py`) and
the new reader. Writer behavior must be byte-identical to the equities
inline version since 7 existing call sites depend on the same payload
shape.
"""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.monitoring.freshness_sidecar import (
    SIDECAR_NAME,
    read_last_check_sidecar,
    write_last_check_sidecar,
)


def test_write_creates_dir_and_sidecar(tmp_path: Path) -> None:
    out = tmp_path / "weather"
    assert not out.exists()
    write_last_check_sidecar(out, source="kalshi_scanner", universe_size=10, tickers_with_signals=3)
    assert (out / SIDECAR_NAME).is_file()


def test_payload_required_fields(tmp_path: Path) -> None:
    out = tmp_path / "d"
    write_last_check_sidecar(
        out, source="forecastex_scanner", universe_size=42, tickers_with_signals=7
    )
    payload = json.loads((out / SIDECAR_NAME).read_text())
    assert payload["source"] == "forecastex_scanner"
    assert payload["universe_size"] == 42
    assert payload["tickers_with_signals"] == 7
    assert "checked_at" in payload
    # Optional field omitted by default
    assert "global_records_seen" not in payload


def test_payload_optional_global_records(tmp_path: Path) -> None:
    out = tmp_path / "d"
    write_last_check_sidecar(
        out,
        source="kalshi_scanner",
        universe_size=5,
        tickers_with_signals=2,
        global_records_seen=120,
    )
    payload = json.loads((out / SIDECAR_NAME).read_text())
    assert payload["global_records_seen"] == 120


def test_write_swallows_oserror(tmp_path: Path, monkeypatch) -> None:
    """Best-effort contract: a sidecar write failure must not raise."""
    out = tmp_path / "d"

    def boom(*args, **kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(Path, "write_text", boom)
    # Should not raise
    write_last_check_sidecar(out, source="x", universe_size=1, tickers_with_signals=0)


def test_read_returns_none_when_missing(tmp_path: Path) -> None:
    assert read_last_check_sidecar(tmp_path) is None


def test_read_returns_dict_when_present(tmp_path: Path) -> None:
    write_last_check_sidecar(tmp_path, source="x", universe_size=10, tickers_with_signals=4)
    data = read_last_check_sidecar(tmp_path)
    assert data is not None
    assert data["source"] == "x"
    assert data["universe_size"] == 10


def test_read_returns_none_on_corrupt_json(tmp_path: Path) -> None:
    (tmp_path / SIDECAR_NAME).write_text("{not json")
    assert read_last_check_sidecar(tmp_path) is None


def test_read_returns_none_on_non_dict_top_level(tmp_path: Path) -> None:
    (tmp_path / SIDECAR_NAME).write_text("[]")
    assert read_last_check_sidecar(tmp_path) is None


def test_equities_alias_still_works(tmp_path: Path) -> None:
    """The `_write_last_check_sidecar` alias kept in equities.ingestion
    must point at the shared writer so 7 existing call sites still work.
    """
    from sibyl.domains.equities.ingestion import _write_last_check_sidecar

    assert _write_last_check_sidecar is write_last_check_sidecar
