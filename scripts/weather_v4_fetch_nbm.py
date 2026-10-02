#!/usr/bin/env python3
"""Fetch the NBM text bulletins the v4 falsifier's features read, and keep only its 20 stations.

INPUT: ``--needs``, a JSON list of {"product": "nbs"|"nbh", "cycle": ISO UTC}, written by the
build's needs pass from ``features.nbs_cycles_for`` / ``nbh_cycle_for``, so exactly the cycles
the features read are fetched. SOURCE: NOAA's open-data bucket (vlab.noaa.gov/web/mdl/
nbm-text-archives), ``noaa-nbm-grib2-pds.s3.amazonaws.com/blend.YYYYMMDD/HH/text/
blend_nb{s,h}tx.tHHz``: one file per cycle, every station, about 28-30 MB.

Each file is fetched with ``curl --limit-rate 4M`` (the PM's cap: the host shares its uplink
with gmk), at least ``MIN_INTERVAL_S`` apart. The 20 stations' blocks are written to
``<root>/<product>_<YYYYMMDD>_<HH>z.txt``, with a sidecar ``.json`` (key, Last-Modified, ETag,
length, the full file's sha256); the full file is deleted. An output that exists is skipped.

404 is a missing cycle: recorded, and the run continues (N's walk-back treats it as absent).
STOPS: 403, 429, any 5xx or other non-200/404, a bulletin missing one of the 20 stations, a
network error, or ``<root>/STOPPED``. PAUSES (waits, never stops) while ``<root>/PAUSE`` exists:
the gmk watcher writes it when gmk's poll cycle slows. Exit 0 complete, 3 stopped, 4 network.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sibyl.research.weather_v4 import nbm_text as nt
from sibyl.research.weather_v4.stations import STATIONS

BUCKET = "https://noaa-nbm-grib2-pds.s3.amazonaws.com"
MIN_INTERVAL_S = 1.0
PAUSE_POLL_S = 30.0
ICAOS = tuple(s.icao for s in STATIONS)


def key(product: str, cycle: datetime) -> str:
    if product not in ("nbs", "nbh"):
        raise ValueError(product)
    return f"blend.{cycle:%Y%m%d}/{cycle:%H}/text/blend_{product}tx.t{cycle:%H}z"


def curl_download(url: str, dest: Path) -> tuple[int, dict[str, str]]:
    """(HTTP status, headers) for url into dest, at most 4 MB/s. Raises OSError on a network
    failure (curl gave no HTTP status)."""
    hdr = dest.with_suffix(".headers")
    proc = subprocess.run(
        [
            "curl",
            "-sS",
            "--limit-rate",
            "4M",
            "--max-time",
            "900",
            "-D",
            str(hdr),
            "-o",
            str(dest),
            "-w",
            "%{http_code}",
            url,
        ],  # fmt: skip
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,  # fmt: skip
    )
    status = int(proc.stdout.strip() or 0)
    if status == 0:
        raise OSError(f"curl rc {proc.returncode}")
    headers = {}
    for line in hdr.read_text(errors="replace").splitlines() if hdr.exists() else []:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    hdr.unlink(missing_ok=True)
    return status, headers


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(root: Path, rec: dict) -> None:
    with open(root / "manifest.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def run(
    root: Path,
    needs: list[tuple[str, datetime]],
    download: Callable[[str, Path], tuple[int, dict[str, str]]] = curl_download,
    stations: tuple[str, ...] = ICAOS,
    min_interval: float = MIN_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> int:
    if min_interval < MIN_INTERVAL_S:
        raise ValueError(f"min_interval below the {MIN_INTERVAL_S} s floor")
    root.mkdir(parents=True, exist_ok=True)
    todo = sorted({(p, c) for p, c in needs}, key=lambda pc: (pc[1], pc[0]))
    todo = [(p, c) for p, c in todo if not (root / f"{p}_{c:%Y%m%d}_{c:%H}z.txt").exists()]
    out(f"NBM: {len(todo)} files to fetch")
    last = None
    for product, cycle in todo:
        if (root / "STOPPED").exists():
            out("stopped: STOPPED exists")
            return 3
        paused = False
        while (root / "PAUSE").exists():
            if not paused:
                out(f"{_now()} paused: gmk's poll cycle is slow")
                paused = True
            sleep(PAUSE_POLL_S)
        if paused:
            out(f"{_now()} resumed")
        if last is not None:
            wait = min_interval - (time.monotonic() - last)
            if wait > 0:
                sleep(wait)
        last = time.monotonic()
        k = key(product, cycle)
        rec: dict = {
            "product": product,
            "cycle": cycle.strftime("%Y-%m-%dT%H:%MZ"),
            "key": k,
            "at": _now(),
        }
        tmp = root / f"{product}_{cycle:%Y%m%d}_{cycle:%H}z.full"
        try:
            status, headers = download(f"{BUCKET}/{k}", tmp)
        except OSError as exc:
            rec.update(status=None, error=type(exc).__name__)
            _log(root, rec)
            out(f"stopped: {type(exc).__name__} on {k} (resumable)")
            return 4
        rec["status"] = status
        if status == 404:
            tmp.unlink(missing_ok=True)
            _log(root, rec)
            continue
        if status != 200:
            rec["body_head"] = (
                tmp.read_bytes()[:200].decode("utf-8", "replace") if tmp.exists() else ""
            )
            tmp.unlink(missing_ok=True)
            _log(root, rec)
            out(f"stopped: HTTP {status} on {k}")
            return 3
        raw = tmp.read_bytes()
        blocks = nt.station_blocks(raw.decode("utf-8", "replace"), stations)
        missing = sorted(set(stations) - set(blocks))
        if missing:
            rec.update(error="stations missing", missing=missing)
            tmp.unlink(missing_ok=True)
            _log(root, rec)
            out(f"stopped: {k} lacks {len(missing)} of the stations")
            return 3
        trimmed = "\n\n".join("\n".join(blocks[s]) for s in stations) + "\n"
        base = root / f"{product}_{cycle:%Y%m%d}_{cycle:%H}z"
        sidecar = {
            "key": k,
            "last_modified": headers.get("last-modified"),
            "etag": headers.get("etag"),
            "content_length": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        base.with_suffix(".json").write_text(json.dumps(sidecar))
        part = base.with_suffix(".txt.tmp")
        part.write_text(trimmed)
        part.replace(base.with_suffix(".txt"))
        tmp.unlink(missing_ok=True)
        rec.update(bytes=len(raw), last_modified=sidecar["last_modified"])
        _log(root, rec)
    out("NBM: complete")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--needs", required=True, type=Path)
    ap.add_argument("--min-interval", type=float, default=MIN_INTERVAL_S)
    args = ap.parse_args(argv)
    if args.min_interval < MIN_INTERVAL_S:
        print(f"refusing: --min-interval below the {MIN_INTERVAL_S} s floor", file=sys.stderr)
        return 1
    needs = [(n["product"], datetime.fromisoformat(n["cycle"].replace("Z", "+00:00")))
             for n in json.loads(args.needs.read_text())]  # fmt: skip
    return run(args.root, needs, min_interval=args.min_interval)


if __name__ == "__main__":
    sys.exit(main())
