"""Which git SHA did THIS running process import? (2026-07-31)

The problem
-----------
Sibyl daemons import their Python package ONCE at startup, so a ``git pull``
changes nothing until a restart. That makes "which build produced this
measurement?" unanswerable after the fact — and unanswerable is the dangerous
part, because the 2026-08-19 pre-registered decision is computed from soak data
accrued across many deploys.

It is not hypothetical. Every measurement-bearing unit on the production host
runs ``Restart=always`` with a 10-30s delay (37 user units), and the journal
shows **6 unattended restarts between 2026-07-27 and 2026-07-30** while 40
commits landed. Each was a moment where a daemon silently re-imported whatever
happened to be on disk. No deploy script can observe that — which is exactly
why the answer has to live in the emitted DATA, not only in a health endpoint.

Resolution order
----------------
1. ``SIBYL_BUILD_SHA`` — **authoritative**. systemd pins env at ``exec`` time,
   so a daemon that was NOT restarted keeps reporting its old SHA even after the
   checkout advances underneath it. That staleness-preserving property is the
   entire point; no other mechanism gives it for free.
2. ``data/deploy/build_stamp.json`` — best-effort for processes with no env
   injected. **This can OVER-CLAIM**: a stale daemon reading a freshly-rewritten
   stamp reports the new SHA. Stated plainly rather than papered over — a
   provenance field that lies is worse than one that is absent.
3. ``git rev-parse HEAD`` — lazy, cached, dev boxes only.
4. ``None``.

Deliberately no eager subprocess at import: an env lookup plus one small file
read is microseconds, a ``fork`` is not, and this module is imported by every
sibyl process.
"""

from __future__ import annotations

import json
import os
import subprocess
from functools import lru_cache
from pathlib import Path

_ENV_VAR = "SIBYL_BUILD_SHA"
_STAMP_RELPATH = Path("data/deploy/build_stamp.json")

# src/sibyl/build.py -> src/sibyl -> src -> repo root
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _from_env() -> str | None:
    sha = (os.environ.get(_ENV_VAR) or "").strip()
    return sha or None


def _from_stamp() -> str | None:
    try:
        payload = json.loads((_REPO_ROOT / _STAMP_RELPATH).read_text())
    except (OSError, ValueError):
        return None
    # `isinstance(payload, dict)` BEFORE `.get`. `json.loads` happily returns a
    # list, None, str, int or bool for well-formed JSON that simply is not an
    # object — `[]`, `null`, `"sha"` all parse fine and then raise
    # AttributeError on `.get`, which is NOT in the except clause above and so
    # escapes this module entirely. The malformed-JSON test covered `{not json`
    # (a ValueError) and therefore missed every one of those shapes.
    #
    # It matters because callers treat provenance as fail-soft: the options
    # trade-log writer evaluates this while building an entry AFTER an order has
    # been placed, so an exception here would surface in the order path rather
    # than losing one provenance field.
    if not isinstance(payload, dict):
        return None
    sha = payload.get("sha")
    return sha.strip() or None if isinstance(sha, str) else None


@lru_cache(maxsize=1)
def _from_git() -> str | None:
    """``cwd`` is pinned to THIS file's repo, never the process CWD.

    ``cli/audit_cli.py``'s private copy omitted ``cwd=`` and therefore read
    whatever repository the process happened to be standing in — a real bug
    that this module retires rather than reproduces.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            cwd=_REPO_ROOT,
            timeout=3,
            check=False,
        )
    except Exception:  # noqa: BLE001 — provenance must never break a caller
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def build_sha() -> str | None:
    """The SHA this process is running, or ``None`` if it cannot be determined.

    ``None``, never a fabricated placeholder: an absent provenance field is
    honest, a wrong one silently corrupts the audit trail it exists to serve.
    """
    return _from_env() or _from_stamp() or _from_git()


def build_sha_or_unknown() -> str:
    """``build_sha()`` for display surfaces that need a non-optional string."""
    return build_sha() or "unknown"


def build_sha_pinned() -> str | None:
    """The sha systemd PINNED at exec, or ``None``. For the MEASUREMENT path.

    ``build_sha()`` falls back to the stamp file and git, which is right for
    display and diagnostics but wrong for data that feeds a pre-registered
    decision: a daemon still running build A starts writing B into the ledger
    the moment a deploy rewrites the stamp underneath it. Over-claiming there
    corrupts the record silently and in the flattering direction.

    This is also what the OCaml writer already does — ``trade_log.ml`` reads
    ``Sys.getenv "SIBYL_BUILD_SHA"`` with no fallback. Both append to the SAME
    file, and ``options_trade_log.py`` documents that the two must stay
    byte-compatible; using ``build_sha()`` on the Python side quietly broke
    that, so the same field meant "pinned at exec" on one line and "whatever
    could be resolved" on the next.

    ``None`` means "this process was not exec-pinned" — a real, checkable fact,
    not a gap.
    """
    return _from_env()


def build_provenance() -> dict[str, str | None]:
    """SHA plus WHERE it came from — the caveat travels with the value.

    A consumer needs to know that ``source="stamp_file"`` may over-claim while
    ``source="env"`` cannot, so the two are never conflated downstream.
    """
    # LAZY. The tuple form evaluated all three resolvers before iterating, so an
    # authoritative env value still paid for a stamp read and a `git rev-parse`
    # subprocess (up to 3s) whose results were then discarded — and, before the
    # isinstance guard above, could still raise on a malformed stamp even when
    # the answer was already known. The docstring promised a resolution ORDER;
    # this makes the code actually short-circuit on it.
    for source, resolver in (
        ("env", _from_env),
        ("stamp_file", _from_stamp),
        ("git", _from_git),
    ):
        value = resolver()
        if value:
            return {"sha": value, "source": source}
    return {"sha": None, "source": None}
