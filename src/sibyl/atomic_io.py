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
predictions, no loud failure. This module closes that window: weights are
written via :func:`atomic_torch_save`, which returns a sha256 of the final
bytes; callers stamp that hash into the sidecar dict BEFORE writing
``config.json`` (via :func:`atomic_write_text`) LAST, so ``config.json``
becomes the commit marker — it can only refer to the weights that were on
disk at the moment it was written.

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

NOTE: ~12 other model save sites outside this blast radius share the same
non-atomic two-write pattern (tabnet, neural_regime, transformer_expert,
gnn_matchup, lstm_sports, conditional_autoencoder, multi_task,
temporal_contrastive, ...) — follow-up material, deliberately not swept
here.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any


class CheckpointIntegrityError(Exception):
    """A loaded checkpoint's weights don't match its recorded ``weights_sha256``.

    Means the weights file and ``config.json`` on disk came from different
    ``save()`` calls — the mixed-write window a crash between two
    non-atomic writes can produce (new weights beside a stale config, or
    vice versa). Legacy artifacts saved before ``weights_sha256`` existed
    have no hash to check and load exactly as before.
    """


def _cleanup_tmp(tmp: str) -> None:
    try:
        os.unlink(tmp)
    except OSError:
        pass


def _carry_mode(tmp: str, path: Path) -> None:
    """``mkstemp`` mints 0600 and ``os.replace`` carries that mode to the
    final path — which flips artifact permissions the moment a root-run
    writer (sibyl-retrain-dl-experts.service has no ``User=``) saves a file
    the ``sibyl``-user daemons must read. Preserve the destination's
    existing mode, or 0644 for a fresh file (what ``write_text`` under the
    default umask produced before this module existed)."""
    try:
        mode = path.stat().st_mode & 0o7777
    except OSError:
        mode = 0o644
    os.chmod(tmp, mode)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write *data* to *path* atomically.

    ``tempfile.mkstemp`` in *path*'s parent dir + write + fsync +
    ``os.replace``. A concurrent reader always sees either the previous
    file's full bytes or the new file's full bytes, never a partial write.
    On any failure (including a failed ``os.replace``) the file at *path*
    is left untouched and the tmp file is removed.
    """
    parent = path.parent
    fd, tmp = tempfile.mkstemp(dir=str(parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _carry_mode(tmp, path)
        os.replace(tmp, str(path))
    except BaseException:
        _cleanup_tmp(tmp)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    """Write *text* to *path* atomically. See :func:`atomic_write_bytes`."""
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_torch_save(obj: Any, path: Path) -> str:
    """``torch.save(obj, path)`` atomically; returns the sha256 hex of the final bytes.

    Saves into a ``tempfile.mkstemp`` file in *path*'s parent dir, fsyncs,
    hashes the tmp file's bytes (identical to the final file's bytes post-
    rename since nothing touches it in between), then ``os.replace``s into
    place. Callers stamp the returned hash into their sidecar config dict
    and write that config LAST — see the module docstring for why that
    ordering is the commit marker that closes the mixed-write window.

    torch is imported lazily so this module stays importable without the
    optional ``torch`` dependency.
    """
    import torch

    parent = path.parent
    fd, tmp = tempfile.mkstemp(dir=str(parent), prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)  # torch.save wants a path, not our fd
    try:
        torch.save(obj, tmp)
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
            data = f.read()
        digest = hashlib.sha256(data).hexdigest()
        _carry_mode(tmp, path)
        os.replace(tmp, str(path))
    except BaseException:
        _cleanup_tmp(tmp)
        raise
    return digest
