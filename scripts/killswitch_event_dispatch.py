"""Kill-switch tripped → Claude diagnostic dispatcher.

Polls ``data/kill_switches/`` for newly-active kill-switch files. For
each strategy that's halted but doesn't yet have a dispatch manifest
on disk, builds a diagnostic prompt (recent trades + risk gates +
intervention ledger context) and spawns a detached Claude session
that posts a 2-paragraph triage to Telegram.

Wiring
------
This script is designed to fire from a 5-minute systemd timer, OR
from the architect daemon's tick (post-watcher) — both are idempotent
because the dispatcher dedup file blocks re-spawning for the same
``(strategy, halted_at)`` tuple.

Skipping
--------
* ``SIBYL_KILLSWITCH_DISPATCH_DISABLED=1`` — short-circuit.
* ``--dry-run`` — manifest preview only.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.event_dispatch import (
    DEFAULT_FIXER_CMD,
    EventManifest,
    dispatch_event,
    now_iso,
    truncate_text,
)

logger = logging.getLogger("sibyl.killswitch_event_dispatch")

DEFAULT_KILL_SWITCH_DIR = Path("data/kill_switches")
DEFAULT_DISPATCH_DIR = Path("data/killswitch_dispatch")
DEFAULT_REVIEW_DIR = Path("data/killswitch")
DISABLED_ENV_VAR = "SIBYL_KILLSWITCH_DISPATCH_DISABLED"

# Recent-trade tail length to attach to the prompt — enough to spot a
# pattern, not so much that the prompt balloons.
DEFAULT_TRADE_TAIL = 50
MAX_TRADE_TAIL_BYTES = 8_000


@dataclass
class KillSwitchManifest(EventManifest):
    """One kill-switch dispatch event."""

    strategy: str = ""
    halted_at: str = ""
    reason: str = ""
    recent_trades_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = super().to_dict()
        d.update(
            {
                "strategy": self.strategy,
                "halted_at": self.halted_at,
                "reason": self.reason,
                "recent_trades_excerpt": self.recent_trades_excerpt,
            }
        )
        return d


# ─── Active-halt enumeration ────────────────────────────────────────────


def list_active_halts(kill_switch_dir: Path = DEFAULT_KILL_SWITCH_DIR) -> list[dict[str, Any]]:
    """Walk ``data/kill_switches/`` and return every active kill-switch.

    Each row carries ``strategy``, ``halted_at`` (file mtime ISO), and
    ``reason`` (file content first line). Returns ``[]`` if the dir is
    missing — degraded systems shouldn't crash this dispatcher.
    """
    if not kill_switch_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(kill_switch_dir.iterdir()):
        if p.is_file() and not p.name.startswith("."):
            try:
                stat = p.stat()
                mtime = stat.st_mtime
                content = p.read_text(errors="replace").strip()
            except OSError as exc:
                logger.warning("could not read kill-switch file %s: %s", p, exc)
                continue
            from datetime import UTC, datetime

            out.append(
                {
                    "strategy": p.name,
                    "halted_at": datetime.fromtimestamp(mtime, tz=UTC).isoformat(),
                    "reason": (content.splitlines()[0] if content else "").strip(),
                }
            )
    return out


# ─── Best-effort context fetchers (degrade to empty on failure) ─────────


def fetch_recent_trades(strategy: str, *, limit: int = DEFAULT_TRADE_TAIL) -> str:
    """Best-effort recent-trades excerpt for ``strategy``.

    Reads ``data/trades.jsonl`` (or whichever path the audit writer uses)
    and filters by strategy. Returns plain text, byte-capped. Empty
    string on any failure — Claude can still triage from the kill-switch
    metadata alone.
    """
    candidates = [
        Path("data/trades.jsonl"),
        Path("data/trade_log.jsonl"),
    ]
    raw = ""
    for path in candidates:
        if not path.is_file():
            continue
        try:
            lines: list[str] = []
            for line in path.read_text(errors="replace").splitlines()[-2000:]:
                if not line.strip():
                    continue
                if strategy in line:
                    lines.append(line)
                    if len(lines) >= limit:
                        break
            raw = "\n".join(lines)
            break
        except OSError as exc:
            logger.warning("trade-log read failed for %s: %s", path, exc)
    text, _ = truncate_text(raw, max_bytes=MAX_TRADE_TAIL_BYTES)
    return text


def build_prompt(
    *,
    strategy: str,
    halted_at: str,
    reason: str,
    recent_trades_excerpt: str,
    review_path_str: str,
) -> str:
    excerpt = recent_trades_excerpt or "(no recent trades found in trade log)"
    return (
        f"# Kill-switch tripped on {strategy} at {halted_at}\n"
        f"\n"
        f"You are the post-incident triage. The kill-switch was set; the\n"
        f"strategy is now halted. The operator wants a 2-paragraph diagnosis\n"
        f"so they can decide between (a) leave halted, (b) clear and resume,\n"
        f"(c) investigate further before either.\n"
        f"\n"
        f"Length: ~2 paragraphs, max ~150 words.\n"
        f"Required structure:\n"
        f"  P1: most likely cause based on the kill-reason + the recent trades.\n"
        f"      Cite specific contracts / fills if the trade log makes that obvious.\n"
        f"  P2: one specific recommendation: 'leave halted because X' or\n"
        f"      'safe to clear because Y' or 'gather Z first'.\n"
        f"\n"
        f"Do NOT recommend clearing the kill-switch unless the trade log makes\n"
        f"the cause clear and benign. Default to 'leave halted'.\n"
        f"\n"
        f"--- kill-switch metadata ---\n"
        f"strategy: {strategy}\n"
        f"halted_at: {halted_at}\n"
        f"reason: {reason or '(file empty)'}\n"
        f"\n"
        f"--- recent trade-log lines (filtered to this strategy) ---\n"
        f"{excerpt}\n"
        f"--- end trades ---\n"
        f"\n"
        f"Write the diagnosis to {review_path_str} (overwriting if present),\n"
        f"then print to stdout. No commentary outside the diagnosis itself.\n"
    )


def manifest_for(active: dict[str, Any], *, review_dir: Path) -> KillSwitchManifest:
    strategy = active["strategy"]
    halted_at = active["halted_at"]
    reason = active.get("reason", "")
    rp = review_dir / f"diagnosis_{strategy}_{halted_at[:19].replace(':', '')}.md"
    recent = fetch_recent_trades(strategy)
    prompt = build_prompt(
        strategy=strategy,
        halted_at=halted_at,
        reason=reason,
        recent_trades_excerpt=recent,
        review_path_str=str(rp),
    )
    # Dedup on (strategy, halted_at) so a single trip → exactly one
    # manifest, even if the timer fires repeatedly while halted.
    key = f"{strategy}_{halted_at[:19].replace(':', '')}"
    return KillSwitchManifest(
        schema_version=1,
        event_type="killswitch_tripped",
        dedup_key=key,
        triggered_at=now_iso(),
        prompt=prompt,
        review_path=str(rp),
        strategy=strategy,
        halted_at=halted_at,
        reason=reason,
        recent_trades_excerpt=recent,
    )


# ─── Top-level orchestration ────────────────────────────────────────────


def dispatch_one(
    active: dict[str, Any],
    *,
    dispatch_dir: Path = DEFAULT_DISPATCH_DIR,
    review_dir: Path = DEFAULT_REVIEW_DIR,
    fixer_cmd: str = DEFAULT_FIXER_CMD,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Dispatch (or skip) one active kill-switch."""
    manifest = manifest_for(active, review_dir=review_dir)
    worker_log = dispatch_dir / f"{manifest.dedup_key}.worker.log"
    worker_cmd = [
        "/bin/sh",
        "-c",
        # The worker just runs the fixer with the prompt on stdin; we
        # don't have a separate worker script for kill-switches because
        # the synchronous claude run is short (~30s for 2 paragraphs).
        # Wrap in /bin/sh so we get sane shell escaping for fixer_cmd.
        fixer_cmd,
    ]
    return dispatch_event(
        manifest=manifest,
        dispatch_dir=dispatch_dir,
        worker_cmd=worker_cmd,
        worker_log_path=worker_log,
        disabled_env_var=DISABLED_ENV_VAR,
        dry_run=dry_run,
    )


def dispatch_all(
    *,
    kill_switch_dir: Path = DEFAULT_KILL_SWITCH_DIR,
    dispatch_dir: Path = DEFAULT_DISPATCH_DIR,
    review_dir: Path = DEFAULT_REVIEW_DIR,
    fixer_cmd: str = DEFAULT_FIXER_CMD,
    dry_run: bool = False,
) -> dict[str, Any]:
    actives = list_active_halts(kill_switch_dir)
    results: list[dict[str, Any]] = []
    for a in actives:
        results.append(
            dispatch_one(
                a,
                dispatch_dir=dispatch_dir,
                review_dir=review_dir,
                fixer_cmd=fixer_cmd,
                dry_run=dry_run,
            )
        )
    return {
        "active_halts": len(actives),
        "dispatched": sum(1 for r in results if r.get("dispatched")),
        "skipped": sum(1 for r in results if not r.get("dispatched")),
        "results": results,
    }


# ─── CLI ────────────────────────────────────────────────────────────────


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Kill-switch tripped → Claude diagnosis dispatcher."
    )
    parser.add_argument("--kill-switch-dir", type=Path, default=DEFAULT_KILL_SWITCH_DIR)
    parser.add_argument("--dispatch-dir", type=Path, default=DEFAULT_DISPATCH_DIR)
    parser.add_argument("--review-dir", type=Path, default=DEFAULT_REVIEW_DIR)
    parser.add_argument(
        "--fixer-cmd",
        default=os.environ.get("SIBYL_KILLSWITCH_FIXER_CMD", DEFAULT_FIXER_CMD),
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    summary = dispatch_all(
        kill_switch_dir=args.kill_switch_dir,
        dispatch_dir=args.dispatch_dir,
        review_dir=args.review_dir,
        fixer_cmd=args.fixer_cmd,
        dry_run=args.dry_run,
    )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_cli())
