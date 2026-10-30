"""The crypto hunt's TRAIN / HOLDOUT split (e2's plan §9.2): the ONE parser of
``configs/hunt/crypto_split.toml`` and of the holdout root's manifest.

THE SPLIT. Four consecutive ET-date ranges, checked contiguous at load:
``train_start .. train_end``, ``holdout_start .. holdout_end``, then everything from
``forward_start`` on (the forward family only). A day before ``train_start`` belongs to no
range. ``excluded_holdout_days`` are holdout days whose outcome was already read (disclosed
exposure): they stay INSIDE the holdout range (:meth:`CryptoSplit.in_holdout` is true for
them, they are never TRAIN) and no writer stores them; :meth:`CryptoSplit.route` does not name
them, callers test ``d in split.excluded_holdout_days``.

THE EFFECTIVE TRAIN (tau rulings 2026-10-29). For crypto specs, TRAIN effectively starts at
``hunt_crypto.CRYPTO_RULE_REGIME_START`` (2025-05-09 00:00 ET), not at ``train_start``:
``hunt_crypto.build_view`` drops every event closing before it (an older settlement rule,
the CFTC filings quoted there; ADR-032 Amendment 2026-10-29 (b)). The toml is unchanged
(byte-frozen); this module still routes those days ``"train"``: by the calendar,
196 of TRAIN's 605 ET days (2024-10-25..2025-05-08) fall before it.

THE EXPOSURE (operator ruling 2026-10-29, verbatim: "Keep it, disclose, require forward";
ADR-032 Amendment 2026-10-29 (c), ``docs/process/2026-10-29-crypto-holdout-exposure.md``).
gmk's ``alpha_event_ledger`` holds crypto predictions and settlements through 2026-08-29, and
repo fixtures carry holdout-dated outcomes. The holdout is kept and the toml is unchanged, but
for crypto it certifies GENERATOR NON-ADAPTIVITY only (no generator-facing text names it:
:mod:`sibyl.research.hunt_crypto_steering`). A crypto validate PASS is a validate step only and
is confirmed by the spec's forward look before any claim.

FAIL CLOSED. :func:`load_crypto_split` raises :class:`CryptoSplitError` (the single error type
of this module) on a missing file, a missing key, a date that does not parse, a storage root
that is absolute or contains ``..``, an excluded day outside the holdout, or ranges out of
order or not contiguous. A reader that cannot load the split must not read or write either
root.

THE ROOTS. ``train_root``, the holdout's root and ``forward_backfill_root`` are paths
RELATIVE to the repo (gmk's checkout) and stay relative here; the caller joins
them to its data base. The holdout root is named only by the toml, by this module, by the
writer (:mod:`sibyl.research.crypto_backfill`) and by ``hunt_crypto.load_holdout``'s body:
:data:`HOLDOUT_READERS`, which a static test pins against the toml's own comment and
enforces over ``src/`` and ``scripts/``. Every other crypto reader refuses a path under the
holdout root through :func:`holdout_path_problem` (``hunt_crypto.assert_train_only``).

THE MANIFEST (``holdout_manifest`` under the holdout root). JSON Lines, one line per stored
parquet file: ``{"close_ts", "event_ticker", "path", "sha256"}`` as canonical JSON
(:func:`manifest_line`), sorted by ``path`` (relative to the holdout root), no outcome field.
:func:`parse_manifest` is its strict reader.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

#: The checkout this module lives in: the data base the split's relative roots join to when
#: a caller names none (on gmk it IS the writer's default ``--data-base``: gmk's checkout).
REPO_ROOT = Path(__file__).resolve().parents[3]
#: The committed split (``configs/hunt/crypto_split.toml``), resolved from this file.
DEFAULT_SPLIT_PATH = REPO_ROOT / "configs" / "hunt" / "crypto_split.toml"

ROUTE_TRAIN = "train"
ROUTE_HOLDOUT = "holdout"
ROUTE_FORWARD = "forward"

_SHA_RE = re.compile(r"[0-9a-f]{64}")
_MANIFEST_KEYS = frozenset({"path", "sha256", "event_ticker", "close_ts"})

#: The ONLY code under ``src/`` and ``scripts/`` that may name the holdout root (tau's
#: ruling on step 1b: the allowlist lives HERE, never in the byte-frozen toml). A whole file,
#: or ``<file>::<function>`` for one function's body. The toml's comment names its readers
#: as "the backfill writer and hunt_crypto.load_holdout"; this parser is the third entry
#: (it reads the key). A static test pins this constant against that comment and scans the
#: tree (``tests/unit/research/test_hunt_crypto_holdout_firewall.py``).
HOLDOUT_READERS = (
    "src/sibyl/research/hunt_crypto_split.py",
    "src/sibyl/research/crypto_backfill.py",
    "src/sibyl/research/hunt_crypto.py::load_holdout",
)


class CryptoSplitError(Exception):
    """The split file or a manifest is missing, incomplete or inconsistent (fail closed)."""


@dataclass(frozen=True)
class CryptoSplit:
    """The parsed split (module docstring, THE SPLIT)."""

    train_start: date
    train_end: date
    holdout_start: date
    holdout_end: date
    forward_start: date
    excluded_holdout_days: frozenset[date]
    train_root: Path
    holdout_root: Path
    forward_backfill_root: Path
    holdout_manifest: str
    series: tuple[str, ...]
    sha256: str

    def in_holdout(self, d: date) -> bool:
        """``holdout_start <= d <= holdout_end``: an EXCLUDED day is in the holdout too."""
        return self.holdout_start <= d <= self.holdout_end

    def route(self, d: date) -> str:
        """``"train"``, ``"holdout"`` or ``"forward"`` for ET date ``d``; raises
        :class:`CryptoSplitError` before ``train_start``. Excluded days route ``"holdout"``."""
        if d < self.train_start:
            raise CryptoSplitError(f"{d} is before the split's train_start {self.train_start}")
        if d <= self.train_end:
            return ROUTE_TRAIN
        if d <= self.holdout_end:
            return ROUTE_HOLDOUT
        return ROUTE_FORWARD


def _need(doc: dict[str, Any], key: str) -> Any:
    if key not in doc:
        raise CryptoSplitError(f"the split has no {key!r}")
    return doc[key]


def _date(doc: dict[str, Any], key: str) -> date:
    return _parse_date(_need(doc, key), key)


def _parse_date(value: Any, what: str) -> date:
    if not isinstance(value, str):
        raise CryptoSplitError(f"{what} is not a YYYY-MM-DD string: {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CryptoSplitError(f"{what} is not a YYYY-MM-DD date: {value!r}") from exc


def _safe_relative(value: Any, what: str) -> PurePosixPath:
    if not isinstance(value, str) or not value:
        raise CryptoSplitError(f"{what} is not a non-empty path string: {value!r}")
    p = PurePosixPath(value)
    if p.is_absolute() or value.startswith(("/", "\\")) or ".." in p.parts or "\\" in value:
        raise CryptoSplitError(f"{what} must be relative without '..': {value!r}")
    return p


def _root(doc: dict[str, Any], key: str) -> Path:
    return Path(_safe_relative(_need(doc, key), key))


def load_crypto_split(path: Path | None = None) -> CryptoSplit:
    """Parse the split at ``path`` (default :data:`DEFAULT_SPLIT_PATH`). Fails closed with
    :class:`CryptoSplitError` (module docstring, FAIL CLOSED)."""
    path = Path(path) if path is not None else DEFAULT_SPLIT_PATH
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CryptoSplitError(f"cannot read the split {path}: {exc}") from exc
    try:
        doc = tomllib.loads(raw.decode())
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CryptoSplitError(f"the split {path} is not TOML: {exc}") from exc
    train_start, train_end = _date(doc, "train_start"), _date(doc, "train_end")
    holdout_start, holdout_end = _date(doc, "holdout_start"), _date(doc, "holdout_end")
    forward_start = _date(doc, "forward_start")
    one = timedelta(days=1)
    if not (
        train_start <= train_end
        and train_end + one == holdout_start
        and holdout_start <= holdout_end
        and holdout_end + one == forward_start
    ):
        raise CryptoSplitError(
            f"the split's ranges are not ordered and contiguous: train {train_start}.."
            f"{train_end}, holdout {holdout_start}..{holdout_end}, forward {forward_start}"
        )
    days = _need(doc, "excluded_holdout_days")
    if not isinstance(days, list):
        raise CryptoSplitError("excluded_holdout_days is not a list")
    excluded = frozenset(_parse_date(d, "an excluded_holdout_days entry") for d in days)
    for d in sorted(excluded):
        if not holdout_start <= d <= holdout_end:
            raise CryptoSplitError(f"excluded day {d} is outside the holdout "
                                   f"{holdout_start}..{holdout_end}")  # fmt: skip
    manifest = _need(doc, "holdout_manifest")
    _safe_relative(manifest, "holdout_manifest")
    series = _need(doc, "series")
    if (
        not isinstance(series, list)
        or not series
        or not all(isinstance(s, str) and s for s in series)
    ):
        raise CryptoSplitError(f"series is not a non-empty list of names: {series!r}")
    return CryptoSplit(
        train_start=train_start,
        train_end=train_end,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        forward_start=forward_start,
        excluded_holdout_days=excluded,
        train_root=_root(doc, "train_root"),
        holdout_root=_root(doc, "holdout_root"),
        forward_backfill_root=_root(doc, "forward_backfill_root"),
        holdout_manifest=str(manifest),
        series=tuple(series),
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def holdout_path_problem(
    path: Path | str, split: CryptoSplit, *, data_base: Path = REPO_ROOT
) -> str | None:
    """Why a TRAIN or FORWARD reader may not open ``path`` (None: it may). The path is
    resolved first (``os.path.realpath``: every symlink, at any depth; ``..``; a relative
    path against the cwd), then refused when:

    * IDENTITY: the resolved path, or any of its resolved ancestors, IS the holdout root
      ``data_base / holdout_root`` (the same ``(st_dev, st_ino)``, when that root exists):
      a symlinked root whose target has another name, or a case variant on a
      case-insensitive filesystem, is the same directory;
    * NAME (the fallback, and kept when the root exists): its components contain the
      holdout root's, compared case-folded (``data/crypto_holdout`` anywhere in it).

    ``data_base`` defaults to this checkout (:data:`REPO_ROOT`), never None. Names, stats
    and resolution only: nothing is opened."""
    real = Path(os.path.realpath(path))
    root = Path(os.path.realpath(Path(data_base) / split.holdout_root))
    want = _identity(root)
    if want is not None:
        for anc in (real, *real.parents):
            if _identity(anc) == want:
                return f"{path} resolves under the holdout root {root} (as {real})"
    name = tuple(p.casefold() for p in split.holdout_root.parts)
    parts = tuple(p.casefold() for p in real.parts)
    for i in range(len(parts) - len(name) + 1):
        if parts[i : i + len(name)] == name:
            return f"{path} resolves into the holdout root ({real})"
    return None


# ── the manifest ───────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    sha256: str
    event_ticker: str
    close_ts: str


def manifest_line(rel_path: str, file_bytes: bytes, event_ticker: str, close_ts: str) -> str:
    """One manifest line: canonical JSON (sorted keys, no whitespace), no trailing newline."""
    rec = {"path": rel_path, "sha256": hashlib.sha256(file_bytes).hexdigest(),
           "event_ticker": event_ticker, "close_ts": close_ts}  # fmt: skip
    return json.dumps(rec, sort_keys=True, separators=(",", ":"))


def parse_manifest(text: str) -> list[ManifestEntry]:
    """The entries of a manifest. Raises :class:`CryptoSplitError` on a line that is not a
    JSON object, missing or extra keys, a non-string value, lines not sorted by ``path``, a
    duplicate path, an absolute path or one with ``..``, or a sha256 not 64 lowercase hex."""
    out: list[ManifestEntry] = []
    for n, line in enumerate(text.splitlines(), 1):
        try:
            rec = json.loads(line)
        except ValueError as exc:
            raise CryptoSplitError(f"manifest line {n} is not JSON") from exc
        if not isinstance(rec, dict) or set(rec) != _MANIFEST_KEYS:
            got = sorted(rec) if isinstance(rec, dict) else type(rec).__name__
            raise CryptoSplitError(f"manifest line {n}: keys {got}, expected "
                                   f"{sorted(_MANIFEST_KEYS)}")  # fmt: skip
        if not all(isinstance(rec[k], str) for k in _MANIFEST_KEYS):
            raise CryptoSplitError(f"manifest line {n}: a value is not a string")
        _safe_relative(rec["path"], f"manifest line {n} path")
        if not _SHA_RE.fullmatch(rec["sha256"]):
            raise CryptoSplitError(f"manifest line {n}: sha256 is not 64 lowercase hex")
        if out and rec["path"] <= out[-1].path:
            why = "duplicate path" if rec["path"] == out[-1].path else "not sorted by path"
            raise CryptoSplitError(f"manifest line {n}: {why}")
        out.append(ManifestEntry(rec["path"], rec["sha256"], rec["event_ticker"],
                                 rec["close_ts"]))  # fmt: skip
    return out
