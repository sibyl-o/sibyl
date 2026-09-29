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
- **One file per book,** named from the book's FULL checkpoint filename
  (:func:`registry_path`), and loaded only by that book. Distinct checkpoint files
  always give distinct registry files.
- **Atomic, durable writes:**
  - a temp file unique to this writer, in the same directory;
  - an explicit mode (0644, or the previous file's);
  - fsync the file, then ``os.replace``, then fsync the directory.
  A reader sees the old file or the new one, never a torn one. Once the directory fsync
  succeeds, a power loss cannot drop the rename; a directory that cannot be synced is
  logged at WARNING, and the save stands.
- **A file that cannot be read or parsed** is renamed aside under a name reserved with
  ``O_EXCL`` (so nothing is ever overwritten), logged at ERROR and counted in
  :data:`LOAD_COUNTS`.
- **The book always starts.** A failed rename-aside, or an unreadable directory, is
  logged at ERROR and counted too, and the registry is empty: a whole book down (a
  crash-loop) is worse than an empty registry.
- **The retired shared file** (:data:`LEGACY_SHARED_NAME`) is never read or written
  again, and every load and search refuses it by name. It is left in place for the
  operator to archive.
- **The MCP read** (:func:`explain_signal`, the whole of ``sibyl_signal_explain``) does not
  follow a link where a book's file is chosen (#2368): a link in the searched tree when it
  is listed is neither listed nor descended, and the read refuses a registry file that is
  itself a link (``O_NOFOLLOW``, on the FINAL component). A link named like a book's file
  is an alias, not a book. Not covered: a parent directory swapped for a link after the
  listing is followed, and a linked ROOT is followed on purpose (macOS's ``/tmp`` is
  ``/private/tmp``). The read also refuses a file that is not a regular one: a FIFO named
  like a registry would otherwise block it forever.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SUFFIX = ".signal_registry.json"
#: The retired shared file. Every book in one directory used to write it, and so
#: corrupt it. Nothing reads or writes it now.
LEGACY_SHARED_NAME = "signal_registry.json"
#: A new registry file's mode. ``mkstemp`` creates 0600; the old ``write_text`` gave
#: 0644 under the usual umask, and a group reader (the MCP server) relies on it.
DEFAULT_MODE = 0o644
#: How many directories below its root :func:`book_registry_files` looks. Checkpoints
#: live at most two below ``data/`` (``data/equities_v8c/``, ``data/tournament/<name>/``),
#: and gmk's ``data/`` holds 314,721 files in 5,513 directories (2026-09-26), so an
#: unbounded walk per MCP call would be slow.
MAX_SEARCH_DEPTH = 2
#: The file that marks the repository root, for :func:`resolve_registry_dir`.
REPO_ROOT_MARKER = "pyproject.toml"
REGISTRY_DIR_ENV = "SIBYL_SIGNAL_REGISTRY_DIR"

#: This process's registry loads by outcome (one book per process). ``corrupt`` (the
#: file could not be read or parsed) and ``aside_failed`` (it could not be renamed
#: aside) are exposed by ``LiveTrader.stats`` and the cycle summary, so an unreadable
#: registry is never silent again.
LOAD_COUNTS: dict[str, int] = {"loaded": 0, "missing": 0, "corrupt": 0, "aside_failed": 0}


def registry_path(checkpoint_path: str | os.PathLike[str]) -> Path:
    """The book's own registry file, beside its checkpoint, named from the checkpoint's
    FULL filename: ``data/paper_mlb_state.json`` ->
    ``data/paper_mlb_state.json.signal_registry.json``. So ``x.json``, ``x.bak``,
    ``x.JSON`` and ``x`` never share one."""
    p = Path(checkpoint_path)
    return p.with_name(p.name + SUFFIX)


def _refuse_legacy(path: Path) -> Path:
    if path.name == LEGACY_SHARED_NAME:
        raise ValueError(f"{path} is the retired shared registry (#2365): never read or written")
    return path


def is_book_registry(path: Path) -> bool:
    """A book's registry file: not the retired shared file, not a renamed-aside file,
    not a writer's temp file."""
    name = path.name
    return (
        name.endswith(SUFFIX)
        and name != LEGACY_SHARED_NAME
        and not name.startswith(".")
        and ".corrupt-" not in name
    )


def save_registry(checkpoint_path: str | os.PathLike[str], registry: dict[str, Any]) -> Path:
    """Write ``registry`` to the book's own file, atomically and durably, and return its
    path.

    An empty registry is written too, so a stale earlier file is never reloaded. A
    failure BEFORE the replace leaves the previous file intact, removes the temp file and
    is raised to the caller. After it, the new file stands: a directory that cannot be
    opened, fsynced or closed is logged (:func:`_fsync_dir`), not raised.
    """
    path = _refuse_legacy(registry_path(checkpoint_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = DEFAULT_MODE
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            os.fchmod(fh.fileno(), mode)
            json.dump(registry, fh, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)
    return path


def _fsync_dir(directory: Path) -> None:
    """Make the rename itself durable. The file is already in place; a directory that
    cannot be opened, fsynced or closed is logged at WARNING, not raised, so the save is
    not reported as failed."""
    try:
        dfd = os.open(directory, os.O_RDONLY)
    except OSError:
        logger.warning("signal registry: could not open %s to fsync it", directory, exc_info=True)
        return
    try:
        os.fsync(dfd)
    except OSError:
        logger.warning("signal registry: could not fsync %s", directory, exc_info=True)
    finally:
        try:
            os.close(dfd)
        except OSError:
            logger.warning("signal registry: could not close %s", directory, exc_info=True)


def load_registry(checkpoint_path: str | os.PathLike[str]) -> dict[str, Any]:
    """This book's registry, or ``{}`` when it has none or it is unreadable. Never raises
    an ``OSError``: the book always starts.

    A file that cannot be read or parsed (not JSON, not a JSON object, or an OSError on
    read) is NOT silently emptied:
    - it is renamed aside to ``<name>.corrupt-<UTC timestamp>[-n]``, a name reserved with
      ``O_EXCL``, so nothing is ever overwritten;
    - the error is logged at ERROR;
    - it is counted in ``LOAD_COUNTS["corrupt"]``. A failed rename-aside is counted in
      ``LOAD_COUNTS["aside_failed"]`` and logged at ERROR too.
    """
    path = _refuse_legacy(registry_path(checkpoint_path))
    try:
        present = path.is_file()
    except OSError as exc:  # e.g. EACCES on the directory: is_file() re-raises it
        LOAD_COUNTS["corrupt"] += 1
        logger.error(
            "signal registry %s cannot be checked (%s). This book starts with an EMPTY registry",
            path,
            exc,
        )
        return {}
    if not present:
        LOAD_COUNTS["missing"] += 1
        return {}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError(f"not a JSON object: {type(data).__name__}")
    except (ValueError, OSError) as exc:  # json.JSONDecodeError is a ValueError
        LOAD_COUNTS["corrupt"] += 1
        moved = _rename_aside(path)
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


def _rename_aside(path: Path) -> str:
    """Move ``path`` to a fresh ``<name>.corrupt-<stamp>[-n]`` and return where it went.

    The target name is RESERVED first with ``O_CREAT | O_EXCL`` (which fails if the name
    exists, atomically), and only then replaced by the unreadable file. A plain
    exists-then-rename check would race, and ``rename`` overwrites on POSIX. A failure
    is logged at ERROR and counted, never raised."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    reserved: Path | None = None
    try:
        for n in range(1000):
            candidate = path.with_name(f"{path.name}.corrupt-{stamp}" + (f"-{n}" if n else ""))
            try:
                os.close(os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                continue
            reserved = candidate
            break
        else:
            raise FileExistsError(f"no free .corrupt-{stamp} name beside {path}")
        os.replace(path, reserved)
        return str(reserved)
    except OSError:
        if reserved is not None:
            with contextlib.suppress(OSError):
                os.unlink(reserved)
        LOAD_COUNTS["aside_failed"] += 1
        logger.exception("signal registry %s: could not rename it aside", path)
        return "NOT MOVED (the rename-aside failed)"


def resolve_registry_dir(
    env: Mapping[str, str] | None = None, start: str | os.PathLike[str] | None = None
) -> tuple[Path | None, str]:
    """Where the books' registries are searched, and how that was decided.

    ``SIBYL_SIGNAL_REGISTRY_DIR`` wins. Otherwise the repository root is found by its
    marker (``pyproject.toml``) upward from ``start`` (this module by default), and the
    directory is ``<root>/data``. Returns ``(None, reason)`` when neither applies."""
    env = os.environ if env is None else env
    override = env.get(REGISTRY_DIR_ENV)
    if override:
        return Path(override), f"{REGISTRY_DIR_ENV}={override}"
    here = Path(start if start is not None else __file__).resolve()
    for d in (here, *here.parents):
        if (d / REPO_ROOT_MARKER).is_file():
            return d / "data", f"the repo root {d} ({REPO_ROOT_MARKER}) + data/"
    return None, f"{REGISTRY_DIR_ENV} is unset and no {REPO_ROOT_MARKER} is above {here}"


def book_registry_files(directory: str | os.PathLike[str]) -> list[Path]:
    """Every book's registry file in ``directory`` or up to :data:`MAX_SEARCH_DEPTH`
    directories below it (books live in subdirectories too), sorted. Never the retired shared
    file, a renamed-aside file or a temp file (:func:`is_book_registry`), and never a link:
    a linked file is an alias of some other file, not a book's, and a linked directory is
    not descended."""
    root = Path(directory)
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        depth = len(Path(dirpath).relative_to(root).parts)
        if depth >= MAX_SEARCH_DEPTH:
            dirnames.clear()
        else:
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        found += [
            Path(dirpath) / f
            for f in filenames
            if is_book_registry(Path(f)) and not os.path.islink(os.path.join(dirpath, f))
        ]
    return sorted(found)


def _read_without_following(path: Path) -> tuple[Any, os.stat_result]:
    """``path``'s parsed JSON and the stat of the very file that was read. The open refuses
    a final-component link (``O_NOFOLLOW``), so a file swapped for one after a listing is
    reported unreadable, never followed; and the stat cannot race a later rename-aside. It
    opens non-blocking and refuses anything but a regular file, so a FIFO cannot hang it."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{path} is not a regular file")
        return json.loads(fh.read()), st


def explain_contract(directory: str | os.PathLike[str] | None, contract_id: str) -> dict[str, Any]:
    """Every book's registration of ``contract_id`` under ``directory`` (the MCP
    ``sibyl_signal_explain`` tool's read), keyed by each file's path relative to it. The
    retired shared file is never read, a link in the tree is not followed (the module
    docstring names the two cases that are), an unreadable book file is reported, and a
    missing directory says so."""
    if directory is None:
        return {"contract_id": contract_id, "found": False,
                "error": "no signal registry directory to search"}  # fmt: skip
    root = Path(directory)
    if not root.is_dir():
        return {"contract_id": contract_id, "found": False,
                "error": f"the signal registry directory {root} does not exist"}  # fmt: skip
    files = book_registry_files(root)
    if not files:
        return {"contract_id": contract_id, "found": False,
                "error": f"no book signal registry under {root}"}  # fmt: skip
    books: dict[str, Any] = {}
    unreadable: list[str] = []
    first: tuple[str, os.stat_result] | None = None
    for path in files:
        key = str(path.relative_to(root))
        try:
            registry, st = _read_without_following(path)
        except (ValueError, OSError):
            unreadable.append(key)
            continue
        if isinstance(registry, dict) and contract_id in registry:
            books[key] = registry[contract_id]
            first = first or (key, st)
    out: dict[str, Any] = {
        "contract_id": contract_id,
        "found": first is not None,
        "signal": books[first[0]] if first is not None else None,
        "books": books,
        "unreadable": unreadable,
    }
    if first is not None:
        mtime = datetime.fromtimestamp(first[1].st_mtime, tz=UTC)
        out["book"] = first[0]
        out["registry_mtime"] = mtime.isoformat()
        out["registry_age_seconds"] = round((datetime.now(UTC) - mtime).total_seconds(), 1)
    return out


def explain_signal(
    contract_id: str,
    env: Mapping[str, str] | None = None,
    start: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """The MCP ``sibyl_signal_explain`` tool, whole. The server's wrapper is one call to
    this, so CI (which does not install the ``mcp`` extra) tests everything the tool does.

    The directory is :func:`resolve_registry_dir`'s (``env`` and ``start`` default to the
    process environment and this module), and the answer says how it was chosen, under
    ``registry_dir``."""
    if not contract_id or not isinstance(contract_id, str):
        raise ValueError("contract_id must be a non-empty string")
    directory, how = resolve_registry_dir(env, start)
    return {**explain_contract(directory, contract_id), "registry_dir": how}
