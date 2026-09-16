"""Local immutable source records for original CPI and FOMC observations.

The digest covers the decoded UTF-8 HTML used by the parser, not HTTP transfer
bytes. This archive preserves evidence; it does not authenticate upstream data
or replicate it to other hosts.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sibyl.domains.economics.data.official_releases import (
    CPIRelease,
    FedDecisionRelease,
    parse_cpi_release,
    parse_fed_release,
)

Release = CPIRelease | FedDecisionRelease


def _canonical(release: Release) -> Release:
    parsed: Release | None
    if isinstance(release, CPIRelease):
        parsed = parse_cpi_release(
            release.source_html, release.source_url, release.year, release.month
        )
    else:
        parsed = parse_fed_release(release.source_html, release.source_url, release.meeting_date)
    if parsed is None or parsed != release:
        raise ValueError("Original release does not match its source evidence")
    return parsed


def _key(identity: tuple) -> str:
    if len(identity) == 3 and identity[0] == "CPI":
        year, month = identity[1:]
        if type(year) is not int or type(month) is not int:
            raise ValueError("Invalid CPI identity")
        date(year, month, 1)
        return f"cpi-{year:04d}-{month:02d}.json"
    if len(identity) == 2 and identity[0] == "FED" and type(identity[1]) is date:
        return f"fed-{identity[1].isoformat()}.json"
    raise ValueError("Unsupported original release identity")


def identity_for(release: Release) -> tuple:
    if isinstance(release, CPIRelease):
        return ("CPI", release.year, release.month)
    return ("FED", release.meeting_date)


def _record(release: Release) -> dict[str, Any]:
    row = asdict(release)
    row["published_at"] = release.published_at.isoformat()
    if isinstance(release, FedDecisionRelease):
        row["meeting_date"] = release.meeting_date.isoformat()
    return row


@dataclass(frozen=True)
class ArchivedRelease:
    release: Release
    captured_at: datetime
    archive_key: str
    record_sha256: str

    def provenance(self) -> dict[str, Any]:
        row = _record(self.release)
        row.pop("source_html")
        return {
            "kind": "economics_original_release_v1",
            **row,
            "captured_at": self.captured_at.isoformat(),
            "archive_key": self.archive_key,
            "record_sha256": self.record_sha256,
        }


class ReleaseArchive:
    def __init__(self, directory: str | Path):
        self.directory = Path(directory)

    def read(self, identity: tuple) -> ArchivedRelease | None:
        key = _key(identity)
        path = self.directory / key
        try:
            body = path.read_bytes()
        except FileNotFoundError:
            return None
        # Corrupt or unsupported records raise. Never fetch and overwrite them.
        envelope = json.loads(body)
        if envelope.get("schema_version") != 1:
            raise ValueError("Unsupported original-release archive schema")
        row = envelope["release"]
        release: Release | None
        if identity[0] == "CPI":
            release = parse_cpi_release(
                row["source_html"], row["source_url"], identity[1], identity[2]
            )
        else:
            release = parse_fed_release(row["source_html"], row["source_url"], identity[1])
        # Compare canonical JSON so bool/int aliases cannot spoof stored values.
        if release is None or json.dumps(row, sort_keys=True) != json.dumps(
            _record(release), sort_keys=True
        ):
            raise ValueError("Archived release does not match its source evidence")
        captured = datetime.fromisoformat(envelope["captured_at"])
        if captured.tzinfo is None or captured < release.published_at:
            raise ValueError("Invalid release capture time")
        return ArchivedRelease(
            release, captured.astimezone(UTC), key, hashlib.sha256(body).hexdigest()
        )

    def store(self, release: Release, *, captured_at: datetime) -> ArchivedRelease:
        release = _canonical(release)
        identity = identity_for(release)
        if captured_at.tzinfo is None or captured_at < release.published_at:
            raise ValueError("Cannot archive before official publication")
        key = _key(identity)
        self.directory.mkdir(parents=True, exist_ok=True)
        body = json.dumps(
            {
                "schema_version": 1,
                "captured_at": captured_at.astimezone(UTC).isoformat(),
                "release": _record(release),
            },
            sort_keys=True,
            allow_nan=False,
        ).encode()
        fd, temporary = tempfile.mkstemp(prefix=".release-", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                # Atomic admission without replacement, including concurrent writers.
                os.link(temporary, self.directory / key)
            except FileExistsError:
                pass
            directory_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            existing = self.read(identity)
            if existing is None or existing.release != release:
                raise ValueError("Conflicting original release already archived")
            return existing
        finally:
            Path(temporary).unlink(missing_ok=True)
