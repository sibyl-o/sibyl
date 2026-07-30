#!/usr/bin/env python3
"""Sweep the Sibyl tree for files not owned by the sibyl user.

Why this exists:

System-scope systemd services occasionally run as root and drop files
into ``~/sibyl/data/`` or ``~/sibyl/src/``, which then block git
status/stash and silently accumulate. Each new offender is a unit that
needs a ``User=sibyl`` drop-in. Catching them within 24h keeps the tree
clean and surfaces the misconfigured unit while it's still fresh in the
journal.

What it does:

  1. ``find /home/sibyl/sibyl -not -user sibyl -not -path '*/.git/*'``
  2. If empty → exit 0 silently (logged at INFO).
  3. If non-empty:
     a. Log offenders (count + first 20 paths) at WARNING.
     b. Try to identify the writing systemd unit by correlating the
        oldest offender's mtime with journalctl entries.
     c. ``--fix`` mode (default in the timer): chown -R sibyl:sibyl
        the tree (idempotent; uses sudo /usr/bin/chown which is
        NOPASSWD-allowed via /etc/sudoers.d/claude-code).
     d. Send a webhook ``broker_connectivity``-style alert when the
        count crosses a noise threshold (≥10 files), or when ``--fix``
        is off and we'd otherwise just report.

Usage:

  Run as a timer (recommended)::
      systemctl --user start sibyl-ownership-sweep.service

  One-shot interactive::
      uv run python scripts/check_file_ownership.py
      uv run python scripts/check_file_ownership.py --fix
      uv run python scripts/check_file_ownership.py --report-only

Exit codes:

  0  — clean, OR fix succeeded (count went to zero)
  1  — drift found and not fixed (report-only mode, or fix failed)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pwd
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("sibyl.ownership_sweep")

DEFAULT_ROOT = Path(os.environ.get("SIBYL_ROOT", "/home/sibyl/sibyl"))
DEFAULT_USER = os.environ.get("SIBYL_OWNER", "sibyl")
ALERT_THRESHOLD_FILES = int(os.environ.get("SIBYL_OWNERSHIP_ALERT_FILES", "10"))


def find_drift(root: Path, owner: str) -> list[Path]:
    """Return all files/dirs in ``root`` not owned by ``owner``.

    Excludes ``.git`` internals (git uses its own perms convention) and
    Python ``__pycache__`` (stale bytecode is always recreatable).
    """
    if not root.exists():
        return []
    proc = subprocess.run(
        [
            "find",
            str(root),
            "-not",
            "-user",
            owner,
            "-not",
            "-path",
            "*/.git/*",
            "-not",
            "-path",
            "*/__pycache__/*",
            "-print",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return [Path(p) for p in proc.stdout.splitlines() if p]


def likely_culprit_unit(oldest: Path) -> str | None:
    """Best-effort: which systemd unit wrote a file at ``oldest``'s mtime?"""
    try:
        mtime = datetime.fromtimestamp(oldest.stat().st_mtime, tz=UTC)
    except OSError:
        return None
    since = mtime.strftime("%Y-%m-%d %H:%M:%S")
    until_ts = mtime.timestamp() + 60
    until = datetime.fromtimestamp(until_ts, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    proc = subprocess.run(
        [
            "journalctl",
            "--no-pager",
            "--since",
            since,
            "--until",
            until,
            "-o",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    units: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        unit = entry.get("_SYSTEMD_UNIT") or entry.get("UNIT")
        if not unit or "@" in unit:
            continue
        if unit.startswith("session-") or unit.endswith("-session.scope"):
            continue
        units[unit] = units.get(unit, 0) + 1
    if not units:
        return None
    return max(units.items(), key=lambda kv: kv[1])[0]


def chown_sweep(root: Path, owner: str) -> bool:
    """Run ``sudo chown -hR owner:owner root`` (NOPASSWD-allowed).

    ``-h`` acts on symlinks themselves rather than their targets. Without it a
    root-owned symlink is the classic ``chown -R`` blind spot: ``find -not -user``
    reports it (find does not follow links either), but the chown silently
    retargets and leaves the link's own ownership untouched, so it can never be
    cleared. None exist in the tree today — verified — but the sweep should not
    depend on that staying true.
    """
    cmd = [
        "sudo",
        "-n",
        "/usr/bin/chown",
        "-hR",
        f"{owner}:{owner}",
        str(root),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        return True
    logger.error("chown failed: rc=%d stderr=%s", proc.returncode, proc.stderr.strip())
    return False


def still_mis_owned(paths: list[Path], owner: str) -> list[Path]:
    """Re-check ONLY the paths ``chown`` was asked to fix.

    A full-tree rescan answers the wrong question. 92 of 122 system-scope
    ``sibyl*`` units run as root, and several are long-running paper traders
    that persist state by atomic write-temp-then-rename every few seconds. The
    sweep's find → chown → find sequence spans ~6 seconds, so a rename lands a
    brand-new root-owned inode at a path chown had already corrected and the
    second scan reports it — a "fix incomplete" that is really "a root daemon
    wrote somewhere during those six seconds."

    Measured on 2026-07-30: root recreated 1, 1 and 0 root-owned inodes over
    three 6-second windows, against observed nightly failures of 1, 2 and 0. The
    rates match, and the one green night is expected variance rather than health.

    Two outcomes are explicitly NOT failures and must not be counted: a path
    that no longer exists (a transient temp file), and a path whose inode was
    replaced by an atomic rename AND now has the right owner. A replaced inode
    that is still mis-owned IS reported — the residual race is now milliseconds
    wide rather than six seconds, which is the actual win. Do not "fix" that by
    comparing pre/post inodes; it would mask real chown failures.

    Everything this function cannot verify counts as STILL MIS-OWNED. It is the
    fail-closed backstop for the sweep, and the full-tree second scan that used
    to catch its mistakes is gone — so "could not check" must never render as
    "checked OK".
    """
    try:
        want_uid = pwd.getpwnam(owner).pw_uid
    except KeyError:
        # Reachable: `--owner 1000` makes `chown 1000:1000` succeed while
        # getpwnam("1000") raises, and an NSS/LDAP hiccup does the same. Empty
        # would read as "all clear" at the call site and exit 0 having verified
        # nothing — the same shape as the bug this whole branch exists to fix.
        logger.error("unknown owner %r — cannot verify the fix; treating all as suspect", owner)
        return list(paths)

    remaining: list[Path] = []
    for p in paths:
        try:
            # lstat, matching `find -not -user`, which does not follow symlinks.
            if p.lstat().st_uid != want_uid:
                remaining.append(p)
        except FileNotFoundError:
            continue  # vanished mid-sweep — not a chown failure
        except OSError as exc:  # noqa: PERF203 — per-path tolerance is the point
            # Fail CLOSED. EACCES on a directory that turned 0700 mid-sweep,
            # ENAMETOOLONG, a transient mount — all previously became "fixed" at
            # a log level nobody reads. A path we cannot stat is a path we
            # cannot verify; the worst case is a false "incomplete" that the
            # next nightly resolves, which is far cheaper than a false green.
            logger.warning("could not re-stat %s (%s) — counting as unverified", p, exc)
            remaining.append(p)
    return remaining


def describe_owner(path: Path) -> str:
    """``uid:gid inode`` for a path, or why it could not be read.

    The sweep used to log only ``len(after)``, so the identity of the offending
    file was never written anywhere and could not be recovered afterwards — the
    dead end this whole investigation hit.
    """
    try:
        st = path.lstat()
    except OSError as exc:
        return f"unreadable ({exc.__class__.__name__})"
    return f"uid={st.st_uid} gid={st.st_gid} inode={st.st_ino}"


def maybe_alert(*, count: int, culprit: str | None, sample: list[Path]) -> None:
    """Send webhook alert if count crosses noise threshold."""
    if count < ALERT_THRESHOLD_FILES:
        return
    try:
        from sibyl.monitoring.webhooks import EVENT_SYSTEM, WebhookNotifier

        notifier = WebhookNotifier.from_env()
        message = (
            f"File-ownership drift in {DEFAULT_ROOT}: {count} files not "
            f"owned by {DEFAULT_USER}" + (f" (likely culprit: {culprit})" if culprit else "")
        )
        notifier.notify_sync(
            event_type=EVENT_SYSTEM,
            message=message,
            details={
                "count": count,
                "culprit_unit": culprit,
                "sample": [str(p) for p in sample[:5]],
            },
            severity="warning",
        )
    except Exception:
        logger.debug("webhook unavailable", exc_info=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--fix",
        action="store_true",
        help="chown -R sibyl:sibyl on drift (default: report only)",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="never chown, just log + alert",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help=f"tree root (default: {DEFAULT_ROOT})",
    )
    parser.add_argument(
        "--owner",
        type=str,
        default=DEFAULT_USER,
        help=f"expected owner (default: {DEFAULT_USER})",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    drift = find_drift(args.root, args.owner)
    if not drift:
        logger.info("clean: 0 files in %s not owned by %s", args.root, args.owner)
        return 0

    culprit = likely_culprit_unit(drift[0])
    logger.warning(
        "drift: %d files not owned by %s (oldest=%s, likely_culprit=%s)",
        len(drift),
        args.owner,
        drift[0],
        culprit or "unknown",
    )
    for p in drift[:20]:
        logger.warning("  %s", p)
    if len(drift) > 20:
        logger.warning("  ... and %d more", len(drift) - 20)

    do_fix = args.fix and not args.report_only
    if do_fix:
        ok = chown_sweep(args.root, args.owner)
        if ok:
            # Re-check the TARGETED paths, not the whole tree — see still_mis_owned.
            after = still_mis_owned(drift, args.owner)
            if not after:
                logger.info("fixed: chown cleared all %d targeted path(s)", len(drift))
                maybe_alert(count=len(drift), culprit=culprit, sample=drift)
                return 0
            logger.error(
                "fix incomplete: %d of %d targeted path(s) still mis-owned after chown",
                len(after),
                len(drift),
            )
            for p in after[:20]:
                logger.error("  %s  %s", p, describe_owner(p))
            if len(after) > 20:
                logger.error("  ... and %d more", len(after) - 20)

    maybe_alert(count=len(drift), culprit=culprit, sample=drift)
    return 1


if __name__ == "__main__":
    sys.exit(main())
