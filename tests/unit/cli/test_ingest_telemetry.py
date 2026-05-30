"""Tests for ingest telemetry parsing (roadmap B0).

The R ingest scripts write a row-count sentinel (via
``src/sibyl/domains/_shared/r_telemetry.R``); ``_read_telemetry`` parses it so
``sibyl ingest`` can warn on a silent 0-row run. Backward-compatible: a missing/
empty/invalid sentinel returns None and the caller behaves exactly as before.
"""

from __future__ import annotations

import json

from sibyl.cli.ingest_cli import _read_telemetry


def test_parses_valid(tmp_path) -> None:
    p = tmp_path / "t.json"
    p.write_text(json.dumps({"rows": 282, "status": "ok", "source": "pbp"}))
    assert _read_telemetry(str(p)) == {"rows": 282, "status": "ok", "source": "pbp"}


def test_zero_rows_parsed(tmp_path) -> None:
    p = tmp_path / "t.json"
    p.write_text('{"rows": 0, "status": "ok", "source": "qbr-history"}')
    d = _read_telemetry(str(p))
    assert d is not None
    assert d["rows"] == 0  # the silent-failure signal the caller warns on


def test_absent_returns_none(tmp_path) -> None:
    assert _read_telemetry(str(tmp_path / "nope.json")) is None


def test_empty_returns_none(tmp_path) -> None:
    p = tmp_path / "t.json"
    p.write_text("")
    assert _read_telemetry(str(p)) is None


def test_invalid_json_returns_none(tmp_path) -> None:
    p = tmp_path / "t.json"
    p.write_text("{not valid json")
    assert _read_telemetry(str(p)) is None


def test_non_dict_returns_none(tmp_path) -> None:
    p = tmp_path / "t.json"
    p.write_text("[1, 2, 3]")
    assert _read_telemetry(str(p)) is None
