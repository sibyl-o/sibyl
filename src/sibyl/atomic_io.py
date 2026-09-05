"""Atomic checkpoint I/O: tmp-file-then-rename writes for model artifacts.

Root-level, single-purpose module (like ``cache.py``/``build.py``) — no
package, safe to import from anywhere without pulling in the rest of
``sibyl``.

Backstory: the five crypto dl-expert sequence models (tft/mamba/itransformer/
kan/wavenet) each ``save()``ed weights and ``config.json`` as two separate,
non-atomic ``write`` calls straight at the final path. A crash between the
two writes (OOM-kill, timeout SIGKILL — both observed on the weekly retrain
unit) leaves a NEW ``.pt`` beside the PREVIOUS run's ``config.json``. When the
two are shape-compatible, ``load()`` succeeds silently with a stale
normalizer baked into the mismatched config — wrong-but-plausible
predictions, no loud failure. This module closes that window: the five
model ``save()``s go through :func:`atomic_checkpoint_save`, whose commit
order (below) guarantees every crash state either loads consistently or
raises :class:`CheckpointIntegrityError`.

Four near-identical module-local copies of the tmp+rename pattern existed
before this module; ``ipc/book_state.py``'s ``_atomic_write_json`` has the
best-of-breed semantics (mkstemp in the target's own directory + fsync +
rename + cleanup-on-``BaseException``) and this module generalizes it to
bytes, text, and ``torch.save`` payloads.

Why ``path.with_suffix(".tmp")`` is rejected as the tmp name: a fixed name
collides across concurrent writers — two processes racing to save into the
same directory would clobber each other's in-progress tmp file.
``tempfile.mkstemp`` mints a unique name on every call, in the SAME
directory as the final path so the closing ``os.replace`` is a same-
filesystem rename (atomic) rather than a cross-filesystem copy.

Commit order (:func:`atomic_checkpoint_save`): the weights are STAGED to a
tmp file and hashed, the config — carrying that hash — is committed FIRST,
and the weights tmp is renamed into place LAST. Every crash state is then
either consistent or fails LOUD at load: a crash between the two commits
leaves the NEW hash-bearing config beside the OLD weights, which is a
:class:`CheckpointIntegrityError` — even when the previous artifact was a
legacy hashless one (the config-last ordering had a one-shot silent window
there; this ordering closes it, per review).

Known windows (deliberate trades, not oversights):

- The two-file checkpoint is still NOT one transaction. The torn state is
  an availability cost (loud error until the next successful ``save()``),
  chosen over the silent-wrong-predictions failure it replaces.
- Single-writer assumption: nothing here serializes two concurrent
  ``save()`` calls into one directory (the weekly retrain unit is the only
  writer of the five model dirs). If a second writer ever appears, add a
  lock around the whole save — per-file atomicity cannot make the PAIR
  transactional across writers.
- Callers own ``mkdir`` of the parent directory, and target paths must not
  be symlinks (``os.replace`` would replace the LINK, and the mode carry
  would read the target's mode onto a file that no longer is the target).

NOTE: ~12 other model save sites outside this blast radius share the same
non-atomic two-write pattern (tabnet, neural_regime, transformer_expert,
gnn_matchup, lstm_sports, conditional_autoencoder, multi_task,
temporal_contrastive, ...) — follow-up material, deliberately not swept
here.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import IO, Any

_HASH_CHUNK = 1 << 20  # 1 MiB — constant-memory hashing for multi-GB weights


class CheckpointIntegrityError(Exception):
    """A loaded checkpoint's weights don't match its recorded ``weights_sha256``.

    Means the weights file and ``config.json`` on disk came from different
    ``save()`` calls — the mixed-write window a crash between two
    non-atomic writes can produce (new weights beside a stale config, or
    vice versa). Legacy artifacts saved before ``weights_sha256`` existed
    have no hash to check and load exactly as before.
    """


def _sha256_stream(f: IO[bytes]) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: f.read(_HASH_CHUNK), b""):
        h.update(chunk)
    return h.hexdigest()


def sha256_file(path: Path) -> str:
    """Streamed sha256 of *path* — constant memory regardless of file size.

    The load-side verifier for ``weights_sha256``; never slurps the file.
    """
    with open(path, "rb") as f:
        return _sha256_stream(f)


def _cleanup_tmp(tmp: str) -> None:
    try:
        os.unlink(tmp)
    except OSError:
        pass


def _fsync_dir(parent: Path) -> None:
    """Make a completed rename crash-durable: fsync the DIRECTORY.

    Syncing the file's bytes does not persist the directory-entry update
    (Linux fsync(2)); without this, power loss after ``os.replace`` can
    lose the rename. Best-effort — a filesystem that refuses directory
    fsync degrades to the pre-module durability, never to an error.
    """
    try:
        dfd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _carry_meta(tmp: str, path: Path) -> None:
    """``mkstemp`` mints 0600 and ``os.replace`` carries that mode to the
    final path — which flips artifact permissions the moment a root-run
    writer (sibyl-retrain-dl-experts.service has no ``User=``) saves a file
    the ``sibyl``-user daemons must read. Carry the destination's existing
    permission bits (special bits deliberately dropped) and, best-effort,
    its ownership; a fresh file gets 0644 (what ``write_text`` under the
    default umask produced before this module existed)."""
    try:
        st = path.stat()
    except OSError:
        os.chmod(tmp, 0o644)
        return
    os.chmod(tmp, stat.S_IMODE(st.st_mode) & 0o777)
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass  # non-root writer over another owner's file — mode carry suffices


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write *data* to *path* atomically.

    ``tempfile.mkstemp`` in *path*'s parent dir + write + fsync +
    ``os.replace`` + directory fsync. A concurrent reader always sees
    either the previous file's full bytes or the new file's full bytes,
    never a partial write. On any failure (including a failed
    ``os.replace``) the file at *path* is left untouched and the tmp file
    is removed.
    """
    parent = path.parent
    fd, tmp = tempfile.mkstemp(dir=str(parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        f = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        _cleanup_tmp(tmp)
        raise
    try:
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _carry_meta(tmp, path)
        os.replace(tmp, str(path))
    except BaseException:
        _cleanup_tmp(tmp)
        raise
    _fsync_dir(parent)


def atomic_write_text(path: Path, text: str) -> None:
    """Write *text* to *path* atomically. See :func:`atomic_write_bytes`."""
    atomic_write_bytes(path, text.encode("utf-8"))


def _stage_torch_save(obj: Any, path: Path) -> tuple[str, str]:
    """``torch.save`` *obj* into an fsynced tmp file beside *path*; return
    ``(tmp_name, sha256_hex)``. The caller owns the tmp: rename it into
    place or clean it up."""
    import torch

    parent = path.parent
    fd, tmp = tempfile.mkstemp(dir=str(parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        f = os.fdopen(fd, "w+b")
    except BaseException:
        os.close(fd)
        _cleanup_tmp(tmp)
        raise
    try:
        with f:
            torch.save(obj, f)
            f.flush()
            os.fsync(f.fileno())
            f.seek(0)
            digest = _sha256_stream(f)
    except BaseException:
        _cleanup_tmp(tmp)
        raise
    return tmp, digest


def atomic_checkpoint_save(
    obj: Any, weights_path: Path, config: dict[str, Any], config_path: Path
) -> str:
    """Save a two-file checkpoint with the loud-on-every-crash ordering.

    Stages the weights (tmp + fsync + streamed sha256), stamps the hash
    into *config* as ``weights_sha256``, commits the config FIRST via
    :func:`atomic_write_text`, then renames the staged weights into place
    LAST. See the module docstring's "Commit order" — a crash between the
    two commits leaves a hash-bearing config beside stale weights, which
    every ``load()`` rejects loudly; there is no silent state, legacy
    predecessors included. Returns the weights sha256 hex.

    *config* is serialized with ``json.dumps(config, indent=2)`` after the
    hash is stamped; the caller's dict is mutated with ``weights_sha256``.
    """
    import json

    tmp, digest = _stage_torch_save(obj, weights_path)
    try:
        config["weights_sha256"] = digest
        atomic_write_text(config_path, json.dumps(config, indent=2))
        _carry_meta(tmp, weights_path)
        os.replace(tmp, str(weights_path))
    except BaseException:
        _cleanup_tmp(tmp)
        raise
    _fsync_dir(weights_path.parent)
    return digest


def atomic_torch_save(obj: Any, path: Path) -> str:
    """``torch.save(obj, path)`` atomically; returns the sha256 hex of the final bytes.

    One file descriptor end to end: ``torch.save`` writes into the
    ``mkstemp`` file object (seekable ``w+b``), the SAME fd is flushed,
    fsynced (writable — no read-only-fsync portability hole), rewound, and
    streamed through sha256 (constant memory), then the tmp is renamed
    into place and the directory fsynced. Callers stamp the returned hash
    into their sidecar config dict and write that config LAST — see the
    module docstring for why that ordering is the commit marker.

    torch is imported lazily so this module stays importable without the
    optional ``torch`` dependency.
    """
    import torch

    parent = path.parent
    fd, tmp = tempfile.mkstemp(dir=str(parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        f = os.fdopen(fd, "w+b")
    except BaseException:
        os.close(fd)
        _cleanup_tmp(tmp)
        raise
    try:
        with f:
            torch.save(obj, f)
            f.flush()
            os.fsync(f.fileno())
            f.seek(0)
            digest = _sha256_stream(f)
        _carry_meta(tmp, path)
        os.replace(tmp, str(path))
    except BaseException:
        _cleanup_tmp(tmp)
        raise
    _fsync_dir(parent)
    return digest
