"""Bounded public-source capture; exact response bytes and request URL are retained."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx

from sibyl.domains.weather.corpus import digest, source_document


def allowed_url(url: str) -> bool:
    u = urlsplit(url)
    if u.scheme != "https" or u.username or u.password or u.fragment:
        return False
    return (
        (u.netloc == "single-runs-api.open-meteo.com" and u.path == "/v1/forecast")
        or (
            u.netloc == "api.weather.gov"
            and re.fullmatch(r"/products/[a-f0-9-]{36}", u.path) is not None
            and not u.query
        )
        or (
            u.netloc == "api.elections.kalshi.com"
            and re.fullmatch(r"/trade-api/v2/markets/KX(?:HIGH|LOW)[A-Z0-9.\-]+", u.path)
            is not None
            and not u.query
        )
    )


async def fetch_capture(url: str, *, client: httpx.AsyncClient | None = None) -> dict:
    if not allowed_url(url):
        raise ValueError("unsupported public source URL")
    if client is None:
        async with httpx.AsyncClient(
            timeout=30,
            follow_redirects=False,
            headers={"User-Agent": "Sibyl offline weather source audit"},
        ) as owned:
            return await fetch_capture(url, client=owned)
    chunks = []
    size = 0
    async with client.stream("GET", url, follow_redirects=False) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > 2_000_000:
                raise ValueError("source exceeds 2MB capture limit")
            chunks.append(chunk)
    raw = b"".join(chunks)
    capture = {
        "version": "weather_source_capture_v1",
        "url": url,
        "captured_at": datetime.now(UTC).isoformat(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "body_base64": base64.b64encode(raw).decode(),
    }
    source_document(capture)
    return capture


def save_capture(capture: dict, directory: Path) -> Path:
    """Content-addressed append-only evidence; conflicting existing bytes fail."""
    source_document(capture)
    if not allowed_url(capture["url"]):
        raise ValueError("unsupported public source URL")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{digest(capture)}.json"
    raw = json.dumps(capture, sort_keys=True, indent=2).encode()
    # Sync a private temporary inode before atomically publishing its name.
    # link() never replaces existing evidence, including concurrent writers.
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(prefix=".capture-", dir=directory, delete=False) as f:
            temporary = Path(f.name)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != raw:
                raise ValueError("conflicting source capture") from None
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path
