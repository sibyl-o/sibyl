"""Shared primitives for event-triggered Claude dispatchers.

Three callers want the same shape today:

* ``scripts/ci_fail_dispatch.py`` — workflow_run failure → patch session
* ``scripts/festina_review_dispatch.py`` — post-run review → 3-para digest
* ``scripts/killswitch_event_dispatch.py`` — kill-switch tripped → diagnosis

All of them: build a manifest, dedup by a stable key, optionally
detach a worker subprocess that invokes ``claude`` non-interactively,
optionally fan a summary out via Telegram. The trigger and prompt are
caller-specific; everything else lives here.

Public API
----------
* :class:`EventManifest` — base dataclass; subclass per caller.
* :func:`truncate_text` — keep tail of a long string under a byte cap.
* :func:`atomic_write_json` — tempfile + rename, no torn writes.
* :func:`already_dispatched` / :func:`manifest_path_for` — dedup helpers.
* :func:`spawn_worker_detached` — Popen with stdin=PIPE, stdout/err to a
  log file, ``start_new_session=True`` so the worker survives the
  parent's exit.
* :func:`run_claude_inline` — synchronous Claude invocation; captures
  stdout to a file and returns a result dict.
* :func:`post_telegram_summary` — fire-and-forget Telegram delivery
  via the existing ``chat_ops.telegram_sender``; best-effort.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Default fixer: invoke `claude` non-interactively. Each script can
# override via env (SIBYL_*_FIXER_CMD) or its own constant.
DEFAULT_FIXER_CMD = "claude --print --dangerously-skip-permissions"


@dataclass
class EventManifest:
    """Self-contained record of one event-dispatch event.

    Subclass and add caller-specific fields (CI run id, festina run id,
    kill-switch strategy, etc.) — keep this base small so the library
    doesn't have to know what each event carries.
    """

    schema_version: int
    event_type: str
    dedup_key: str
    triggered_at: str
    prompt: str
    review_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _have(binary: str) -> bool:
    return shutil.which(binary) is not None


# ─── Pure helpers ───────────────────────────────────────────────────────


def truncate_text(text: str, *, max_bytes: int, marker: str | None = None) -> tuple[str, int]:
    """Keep the *tail* of a long string within ``max_bytes``.

    Returns ``(maybe_truncated, total_bytes_of_input)`` so the caller
    can record original size in the manifest. ``marker`` defaults to
    ``"...[truncated <N> bytes]..."``.
    """
    raw = text.encode("utf-8", errors="replace")
    total = len(raw)
    if total <= max_bytes:
        return text, total
    keep = raw[-max_bytes:]
    s = keep.decode("utf-8", errors="replace")
    # Drop the (likely partial) first line in the kept window.
    if "\n" in s:
        s = s.split("\n", 1)[1]
    head = marker if marker else f"...[truncated {total - max_bytes} bytes]..."
    return f"{head}\n{s}", total


def dedup_key_sha1(seed: str, *, prefix: str = "") -> str:
    """Stable key from any seed string. Truncated SHA1; non-cryptographic.

    Format: ``"<prefix>_<sha1[:16]>"`` if prefix is set, else just
    ``sha1[:16]``. Used as a filename component, so prefer ASCII-safe
    seeds.
    """
    h = hashlib.sha1(seed.encode()).hexdigest()[:16]  # noqa: S324 — non-crypto dedup
    return f"{prefix}_{h}" if prefix else h


def atomic_write_json(path: Path, data: dict[str, Any]) -> Path:
    """Write JSON to ``path`` via tempfile + os.replace.

    Creates parent dirs. ``data`` is encoded with ``default=str`` so
    datetimes / Paths serialize cleanly without the caller pre-coercing.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    os.replace(tmp, path)
    return path


def manifest_path_for(dispatch_dir: Path, key: str) -> Path:
    return Path(dispatch_dir) / f"{key}.json"


def already_dispatched(dispatch_dir: Path, key: str) -> bool:
    return manifest_path_for(dispatch_dir, key).is_file()


# ─── Spawn / inline ─────────────────────────────────────────────────────


def spawn_worker_detached(
    *,
    cmd: list[str],
    log_path: Path,
    stdin_data: str | None = None,
) -> int | None:
    """Popen a detached worker; return its pid or ``None`` on failure.

    Both stdout and stderr redirect to ``log_path`` (append mode) so
    post-mortem is recoverable. ``start_new_session=True`` so the
    worker survives the dispatcher's exit (the systemd ExecStopPost or
    the GH Actions step).
    """
    if not cmd or not _have(cmd[0]):
        logger.error("worker binary not found: %r", cmd[0] if cmd else None)
        return None
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = log_path.open("ab")
    try:
        proc = subprocess.Popen(  # noqa: S603 — operator-controlled cmd
            cmd,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("worker spawn failed: %s", exc)
        return None
    if stdin_data is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_data.encode("utf-8"))
            proc.stdin.close()
        except (OSError, BrokenPipeError):
            pass
    return int(proc.pid)


def run_claude_inline(
    *,
    prompt: str,
    output_path: Path | None = None,
    fixer_cmd: str = DEFAULT_FIXER_CMD,
    timeout_s: int = 300,
) -> dict[str, Any]:
    """Synchronous Claude invocation. Captures stdout to ``output_path``.

    Returns a result dict::

        {"ok": bool, "stdout": str, "stderr_excerpt": str,
         "returncode": int, "reason": str (only if !ok)}

    Used by callers that prefer to wait on the review (festina) and by
    tests. Detached spawns should use :func:`spawn_worker_detached`.
    """
    cmd = shlex.split(fixer_cmd)
    if not cmd or not _have(cmd[0]):
        return {"ok": False, "reason": "fixer_unavailable", "fixer_cmd": fixer_cmd}
    try:
        proc = subprocess.run(  # noqa: S603 — operator-controlled cmd
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timeout", "timeout_s": timeout_s}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "reason": f"spawn_failed: {exc}"}
    stdout = (proc.stdout or "").strip()
    if output_path is not None:
        op = Path(output_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(stdout + "\n")
    return {
        "ok": True,
        "stdout": stdout,
        "stdout_bytes": len(stdout),
        "stderr_excerpt": (proc.stderr or "")[-500:],
        "returncode": proc.returncode,
    }


# ─── Telegram delivery (optional) ───────────────────────────────────────


def post_telegram_summary(
    text: str,
    *,
    parse_mode: str | None = "Markdown",
    max_chars: int = 4000,
) -> bool:
    """Best-effort Telegram delivery. Returns True iff send succeeded.

    Truncates to ``max_chars`` so the caller doesn't accidentally bust
    Telegram's 4096-char limit. Caller assembles the header + body;
    this just hands the whole blob to ``send_telegram_text``.
    """
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n\n…(truncated)"
    try:
        from sibyl.chat_ops.telegram_sender import send_telegram_text
    except ImportError as exc:  # pragma: no cover
        logger.warning("telegram_sender import failed: %s", exc)
        return False
    try:
        result = send_telegram_text(text, parse_mode=parse_mode)
        return bool(getattr(result, "ok", False))
    except Exception:  # noqa: BLE001 — never raise from delivery
        logger.exception("telegram send failed")
        return False


# ─── Top-level orchestration helper ─────────────────────────────────────


def dispatch_event(
    *,
    manifest: EventManifest,
    dispatch_dir: Path,
    worker_cmd: list[str],
    worker_log_path: Path,
    disabled_env_var: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Generic dispatch: env-disable check → dedup → manifest write → spawn.

    The caller has already built the manifest (with prompt, dedup_key,
    review_path, etc.). This function only handles the shared
    plumbing. Returns a result dict including ``dispatched`` (bool),
    ``reason`` (when not dispatched), and ``manifest_path`` /
    ``worker_pid`` (when dispatched).
    """
    if disabled_env_var and os.environ.get(disabled_env_var):
        return {"dispatched": False, "reason": disabled_env_var}

    if already_dispatched(dispatch_dir, manifest.dedup_key):
        return {
            "dispatched": False,
            "reason": "already_dispatched",
            "dedup_key": manifest.dedup_key,
        }

    if dry_run:
        return {
            "dispatched": False,
            "reason": "dry_run",
            "dedup_key": manifest.dedup_key,
            "manifest": manifest.to_dict(),
        }

    manifest_file = atomic_write_json(
        manifest_path_for(dispatch_dir, manifest.dedup_key),
        manifest.to_dict(),
    )
    pid = spawn_worker_detached(
        cmd=worker_cmd,
        log_path=worker_log_path,
        stdin_data=manifest.prompt,
    )
    return {
        "dispatched": pid is not None,
        "dedup_key": manifest.dedup_key,
        "manifest_path": str(manifest_file),
        "worker_log_path": str(worker_log_path),
        "worker_pid": pid,
    }


def now_iso() -> str:
    """Helper for triggered_at fields. Always UTC, ISO 8601."""
    return datetime.now(UTC).isoformat()


__all__ = [
    "DEFAULT_FIXER_CMD",
    "EventManifest",
    "already_dispatched",
    "atomic_write_json",
    "dedup_key_sha1",
    "dispatch_event",
    "manifest_path_for",
    "now_iso",
    "post_telegram_summary",
    "run_claude_inline",
    "spawn_worker_detached",
    "truncate_text",
]
