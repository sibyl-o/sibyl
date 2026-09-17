"""Retained FRED point-vintage responses for historical macro inputs.

FRED real-time dates resolve revisions only to a day. Decisions conservatively
use the previous New York date. These captures establish the requested upstream
vintage, not a claim that this process captured or traded it in the past.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pandas as pd

from sibyl.civil import Basis, civil_day
from sibyl.domains.economics.features import ECONOMICS_FRED_SERIES

ENDPOINT = "https://api.stlouisfed.org/fred/series/observations"
VERSION = "fred_point_vintage_v1"
MAX_BYTES = 2_000_000


def vintage_for_decision(decision_at: datetime) -> date:
    if decision_at.tzinfo is None:
        raise ValueError("historical decision must include timezone")
    return civil_day(decision_at, Basis.KALSHI_ET) - timedelta(days=1)


def request_parameters(series_id: str, vintage: date) -> dict[str, str]:
    if series_id not in ECONOMICS_FRED_SERIES or type(vintage) is not date:
        raise ValueError("unsupported FRED series or vintage")
    return {
        "series_id": series_id,
        "file_type": "json",
        "realtime_start": str(vintage),
        "realtime_end": str(vintage),
        "observation_start": str(vintage - timedelta(days=730)),
        "observation_end": str(vintage),
        "units": "lin",
        "output_type": "1",
        "sort_order": "asc",
        "offset": "0",
        "limit": "100000",
    }


def make_capture(request: dict[str, str], raw: bytes, *, captured_at: datetime) -> dict:
    if captured_at.tzinfo is None:
        raise ValueError("capture time must include timezone")
    capture = {
        "version": VERSION,
        "endpoint": ENDPOINT,
        "request": dict(request),
        "captured_at": captured_at.astimezone(UTC).isoformat(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "body_base64": base64.b64encode(raw).decode(),
    }
    validate_capture(capture)
    return capture


def validate_capture(capture: dict) -> tuple[str, date, pd.DataFrame]:
    """Reparse the response, enforcing one complete, untransformed point vintage."""
    try:
        request = capture["request"]
        series = request["series_id"]
        vintage = date.fromisoformat(request["realtime_start"])
        if (
            capture["version"] != VERSION
            or capture["endpoint"] != ENDPOINT
            or request != request_parameters(series, vintage)
        ):
            raise ValueError("unsupported vintage request identity")
        captured = datetime.fromisoformat(capture["captured_at"])
        if captured.tzinfo is None or civil_day(captured, Basis.INTERNAL_UTC) < vintage:
            raise ValueError("capture predates requested vintage")
        encoded = capture["body_base64"]
        if len(encoded) > MAX_BYTES * 2:
            raise ValueError("oversized FRED capture")
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_BYTES or hashlib.sha256(raw).hexdigest() != capture["sha256"]:
            raise ValueError("FRED response digest mismatch")
        response = json.loads(raw)
        rows = response["observations"]
        if (
            not isinstance(rows, list)
            or response.get("realtime_start") != str(vintage)
            or response.get("realtime_end") != str(vintage)
            or response.get("units") != "lin"
            or type(response.get("output_type")) is not int
            or response["output_type"] != 1
            or type(response.get("count")) is not int
            or response["count"] != len(rows)
            or type(response.get("offset")) is not int
            or response["offset"] != 0
        ):
            raise ValueError("revised, transformed or incomplete FRED response")
        start = date.fromisoformat(request["observation_start"])
        dates, values = [], []
        seen: set[date] = set()
        for row in rows:
            observation = date.fromisoformat(row["date"])
            if (
                not start <= observation <= vintage
                or observation in seen
                or row.get("realtime_start") != str(vintage)
                or row.get("realtime_end") != str(vintage)
            ):
                raise ValueError("future, duplicate or wrong-vintage FRED observation")
            seen.add(observation)
            value = row["value"]
            if value == ".":
                continue  # FRED's explicit unavailable observation, never zero.
            if not isinstance(value, str) or not math.isfinite(float(value)):
                raise ValueError("invalid FRED numeric observation")
            dates.append(str(observation))
            values.append(float(value))
        if dates != sorted(dates) or not dates:
            raise ValueError("empty or unordered FRED observations")
        frame = pd.DataFrame({"timestamp": pd.to_datetime(dates, utc=True), "value": values})
        return series, vintage, frame
    except (KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError("malformed FRED vintage capture") from exc


class VintageArchive:
    """One immutable response per series/date, atomically retained and validated."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)

    def _path(self, series: str, vintage: date) -> Path:
        request_parameters(series, vintage)
        return self.directory / f"{series}-{vintage}.json"

    def store(self, capture: dict) -> Path:
        series, vintage, _ = validate_capture(capture)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self._path(series, vintage)
        raw = json.dumps(capture, sort_keys=True, allow_nan=False).encode()
        fd, temporary = tempfile.mkstemp(prefix=".vintage-", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
            directory_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            existing = json.loads(path.read_bytes())
            validate_capture(existing)
            if (
                existing["request"] != capture["request"]
                or existing["body_base64"] != capture["body_base64"]
            ):
                raise ValueError("conflicting retained FRED vintage")
            return path
        finally:
            Path(temporary).unlink(missing_ok=True)

    def load(self, series: str, vintage: date) -> tuple[pd.DataFrame, dict[str, Any]]:
        raw = self._path(series, vintage).read_bytes()
        capture = json.loads(raw)
        actual_series, actual_vintage, frame = validate_capture(capture)
        if (actual_series, actual_vintage) != (series, vintage):
            raise ValueError("vintage archive key/content mismatch")
        return frame, {
            "series_id": series,
            "vintage_date": str(vintage),
            "response_sha256": capture["sha256"],
            "record_sha256": hashlib.sha256(raw).hexdigest(),
            "captured_at": capture["captured_at"],
            "endpoint": ENDPOINT,
        }

    def context(self, decision_at: datetime, *, series_ids: list[str]) -> dict[str, Any]:
        if not series_ids or len(series_ids) != len(set(series_ids)):
            raise ValueError("explicit unique macro series roster required")
        vintage = vintage_for_decision(decision_at)
        macro, proofs = {}, []
        for series in series_ids:
            frame, proof = self.load(series, vintage)
            macro[series] = frame
            proofs.append(proof)
        return {
            "macro": macro,
            "historical_macro_provenance": {
                "version": VERSION,
                "decision_at": decision_at.isoformat(),
                "vintage_date": str(vintage),
                "sources": proofs,
            },
        }


def capture_vintage(
    series: str, vintage: date, *, api_key: str, client: httpx.Client | None = None
) -> dict:
    """Read the official FRED endpoint; never retain/log a credential-bearing URL."""
    if not api_key:
        raise ValueError("FRED_API_KEY is required")
    request = request_parameters(series, vintage)
    if client is None:
        with httpx.Client(timeout=30, follow_redirects=False) as owned:
            return capture_vintage(series, vintage, api_key=api_key, client=owned)
    try:
        with client.stream(
            "GET", ENDPOINT, params={**request, "api_key": api_key}, follow_redirects=False
        ) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("oversized FRED capture")
                chunks.append(chunk)
        return make_capture(request, b"".join(chunks), captured_at=datetime.now(UTC))
    except httpx.HTTPError:
        # HTTP exception text embeds the request URL, including the API key.
        raise ValueError("FRED vintage capture failed") from None


def main(argv: list[str] | None = None) -> None:
    """Explicit capture/import only: never discover dates or refresh old records."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("capture", "import"):
        sub = commands.add_parser(command)
        sub.add_argument("--series", required=True, choices=sorted(ECONOMICS_FRED_SERIES))
        sub.add_argument("--vintage", required=True, type=date.fromisoformat)
        sub.add_argument("--archive", required=True, type=Path)
        if command == "import":
            sub.add_argument("--response", required=True, type=Path)
            sub.add_argument("--captured-at", required=True, type=datetime.fromisoformat)
    args = parser.parse_args(argv)
    if args.command == "capture":
        capture = capture_vintage(
            args.series, args.vintage, api_key=os.environ.get("FRED_API_KEY", "")
        )
    else:
        with args.response.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        capture = make_capture(
            request_parameters(args.series, args.vintage), raw, captured_at=args.captured_at
        )
    print(VintageArchive(args.archive).store(capture))


if __name__ == "__main__":
    main()
