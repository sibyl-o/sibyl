"""Each book's signal registry, persisted to ITS OWN file, atomically (#2365).

``LiveTrader._signal_registry`` pairs a settlement with the signal that opened it. It
survives restarts through a file written at shutdown and read at startup.

**What went wrong.** Until #2365 that file was ``Path(checkpoint_path).parent /
"signal_registry.json"``: ONE file for every book whose checkpoint shares a directory,
which was 12 books in gmk's ``data/`` (2026-09-26).
- Every restart loaded the LAST writer's registry. On 09-23 at 23:56, four books saved
  3495, 3530, 3517 and 3525 entries, and all four loaded 3525.
- The 09-24 17:24 shutdowns wrote it concurrently, within 106 ms, and corrupted it
  ("Extra data: line 1 column 1739902"). All 12 books then loaded nothing, silently,
  for two days.

**Now:**
- **One file per book,** named from the book's own checkpoint file (:func:`registry_path`),
  and loaded only by that book.
- **Atomic writes:** a temp file in the same directory, fsync, then ``os.replace``. A
  reader sees the old file or the new one, never a torn one.
- **A file that does not parse** is renamed aside (never overwriting), logged at ERROR
  and counted in :data:`LOAD_COUNTS`. The book still starts, with an empty registry: a
  whole book down is worse than an empty registry.
- **The retired shared file** (:data:`LEGACY_SHARED_NAME`) is never read or written
  again. It is left in place for the operator to archive.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SUFFIX = ".signal_registry.json"
#: The retired shared file. Every book in one directory used to write it, and so
#: corrupt it. Nothing reads or writes it now.
LEGACY_SHARED_NAME = "signal_registry.json"

#: This process's registry loads by outcome (one book per process). ``corrupt`` is
#: exposed by ``LiveTrader.stats`` and the cycle summary, so an unreadable registry is
#: never silent again.
LOAD_COUNTS: dict[str, int] = {"loaded": 0, "missing": 0, "corrupt": 0}


def registry_path(checkpoint_path: str | os.PathLike[str]) -> Path:
    """The book's own registry file, beside its checkpoint:
    ``data/paper_mlb_state.json`` -> ``data/paper_mlb_state.signal_registry.json``."""
    p = Path(checkpoint_path)
    return p.with_name((p.stem if p.suffix else p.name) + SUFFIX)


def save_registry(checkpoint_path: str | os.PathLike[str], registry: dict[str, Any]) -> Path:
    """Write ``registry`` to the book's own file, atomically, and return its path.

    An empty registry is written too, so a stale earlier file is never reloaded. On any
    failure the previous file is left intact and the temp file is removed; the error is
    raised to the caller.
    """
    path = registry_path(checkpoint_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(registry, fh, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def load_registry(checkpoint_path: str | os.PathLike[str]) -> dict[str, Any]:
    """This book's registry, or ``{}`` when it has none or it is unreadable.

    An unreadable file (not JSON, or not a JSON object) is NOT silently emptied:
    - it is renamed aside to ``<name>.corrupt-<UTC timestamp>``, with a numeric suffix if
      that name is taken, so nothing is overwritten;
    - the error is logged at ERROR;
    - it is counted in ``LOAD_COUNTS["corrupt"]``.
    """
    path = registry_path(checkpoint_path)
    if not path.is_file():
        LOAD_COUNTS["missing"] += 1
        return {}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError(f"not a JSON object: {type(data).__name__}")
    except (ValueError, OSError) as exc:  # json.JSONDecodeError is a ValueError
        LOAD_COUNTS["corrupt"] += 1
        aside = _aside(path)
        try:
            os.rename(path, aside)
            moved = str(aside)
        except OSError:
            logger.exception("signal registry %s: could not rename it aside", path)
            moved = "NOT MOVED (rename failed)"
        logger.error(
            "signal registry %s is unreadable (%s); renamed aside to %s. This book starts "
            "with an EMPTY registry: positions open across this restart settle without "
            "their registration",
            path,
            exc,
            moved,
        )
        return {}
    LOAD_COUNTS["loaded"] += 1
    logger.info("Loaded signal registry (%d entries) from %s", len(data), path)
    return data


def _aside(path: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{path.name}.corrupt-{stamp}")
    n = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.corrupt-{stamp}-{n}")
        n += 1
    return candidate


def book_registry_files(directory: str | os.PathLike[str]) -> list[Path]:
    """Every book's registry file in ``directory`` (not the retired shared file, not the
    renamed-aside ones), sorted."""
    return sorted(Path(directory).glob(f"*{SUFFIX}"))


def explain_contract(directory: str | os.PathLike[str], contract_id: str) -> dict[str, Any]:
    """Every book's registration of ``contract_id`` in ``directory`` (the MCP
    ``sibyl_signal_explain`` tool's read). The retired shared file is never read, and an
    unreadable book file is reported, not skipped silently."""
    files = book_registry_files(directory)
    if not files:
        return {"contract_id": contract_id, "found": False,
                "error": f"no book signal registry in {directory}"}  # fmt: skip
    books: dict[str, Any] = {}
    unreadable: list[str] = []
    first: Path | None = None
    for path in files:
        try:
            registry = json.loads(path.read_text())
        except (ValueError, OSError):
            unreadable.append(path.name)
            continue
        if isinstance(registry, dict) and contract_id in registry:
            books[path.name] = registry[contract_id]
            first = first or path
    out: dict[str, Any] = {
        "contract_id": contract_id,
        "found": first is not None,
        "signal": books[first.name] if first is not None else None,
        "books": books,
        "unreadable": unreadable,
    }
    if first is not None:
        mtime = datetime.fromtimestamp(first.stat().st_mtime, tz=UTC)
        out["book"] = first.name
        out["registry_mtime"] = mtime.isoformat()
        out["registry_age_seconds"] = round((datetime.now(UTC) - mtime).total_seconds(), 1)
    return out
