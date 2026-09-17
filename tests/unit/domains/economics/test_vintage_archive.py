"""Point-in-time macro inputs cannot silently use today's revised history."""

import base64
import hashlib
import json
from copy import deepcopy
from datetime import UTC, date, datetime

import pytest

from sibyl.domains.economics.data.vintage_archive import (
    VintageArchive,
    make_capture,
    request_parameters,
    validate_capture,
    vintage_for_decision,
)


def captured(series="DFF"):
    vintage = date(2026, 9, 15)
    request = request_parameters(series, vintage)
    body = json.dumps(
        {
            "realtime_start": str(vintage),
            "realtime_end": str(vintage),
            "units": "lin",
            "output_type": 1,
            "count": 2,
            "offset": 0,
            "observations": [
                {
                    "date": "2026-09-14",
                    "value": "4.5",
                    "realtime_start": str(vintage),
                    "realtime_end": str(vintage),
                },
                {
                    "date": "2026-09-15",
                    "value": ".",
                    "realtime_start": str(vintage),
                    "realtime_end": str(vintage),
                },
            ],
        }
    ).encode()
    return make_capture(request, body, captured_at=datetime(2026, 9, 16, tzinfo=UTC))


def test_previous_ny_day_not_current_utc_day():
    assert vintage_for_decision(datetime(2026, 9, 16, 1, tzinfo=UTC)) == date(2026, 9, 14)
    with pytest.raises(ValueError):
        vintage_for_decision(datetime(2026, 9, 16))


def test_archive_roundtrip_and_historical_dataframe(tmp_path):
    archive = VintageArchive(tmp_path)
    record = captured()
    archive.store(record)
    frame, proof = archive.load("DFF", date(2026, 9, 15))
    assert list(frame.value) == [4.5]
    assert proof["vintage_date"] == "2026-09-15"
    assert "api_key" not in json.dumps(record)
    assert archive.store(record) == archive.store(record)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(realtime_end="2026-09-16"),
        lambda d: d.update(units="pch"),
        lambda d: d.update(count=3),
        lambda d: d.update(offset=1),
        lambda d: d["observations"][0].update(date="2026-09-16"),
        lambda d: d["observations"][0].update(value="NaN"),
        lambda d: d["observations"][0].update(realtime_start="2026-09-16"),
    ],
)
def test_revised_future_or_partial_response_is_refused(change):
    record = captured()
    body = json.loads(base64.b64decode(record["body_base64"]))
    change(body)
    raw = json.dumps(body).encode()
    record["body_base64"] = base64.b64encode(raw).decode()
    record["sha256"] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(ValueError):
        validate_capture(record)


def test_different_bytes_cannot_replace_retained_vintage(tmp_path):
    archive = VintageArchive(tmp_path)
    archive.store(captured())
    changed = deepcopy(captured())
    raw = base64.b64decode(changed["body_base64"]).replace(b"4.5", b"4.6")
    changed["body_base64"] = base64.b64encode(raw).decode()
    changed["sha256"] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(ValueError, match="conflict"):
        archive.store(changed)


def test_missing_vintage_does_not_fall_back_to_another_date(tmp_path):
    archive = VintageArchive(tmp_path)
    archive.store(captured())
    with pytest.raises(FileNotFoundError):
        archive.load("DFF", date(2026, 9, 14))


def test_module_import_cli_retains_explicit_upstream_vintage(tmp_path):
    import subprocess
    import sys

    record = captured()
    raw = tmp_path / "response.json"
    raw.write_bytes(base64.b64decode(record["body_base64"]))
    archive = tmp_path / "archive"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "sibyl.domains.economics.data.vintage_archive",
            "import",
            "--series",
            "DFF",
            "--vintage",
            "2026-09-15",
            "--archive",
            str(archive),
            "--response",
            str(raw),
            "--captured-at",
            record["captured_at"],
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    frame, proof = VintageArchive(archive).load("DFF", date(2026, 9, 15))
    assert frame.value.tolist() == [4.5]
    assert proof["response_sha256"] == record["sha256"]


def test_import_cli_requires_explicit_capture_time(tmp_path):
    from sibyl.domains.economics.data.vintage_archive import main

    with pytest.raises(SystemExit):
        main(
            [
                "import",
                "--series",
                "DFF",
                "--vintage",
                "2026-09-15",
                "--archive",
                str(tmp_path),
                "--response",
                str(tmp_path / "response.json"),
            ]
        )
