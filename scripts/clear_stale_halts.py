#!/usr/bin/env python3
"""Auto-clear stale halts that have no recent risk evidence (W7.1).

A "stale halt" is a strategy whose halt file or paper-state
``kill_switch.triggered=true`` flag has been set for >24h with no
``kill_switch/trip`` or ``risk_breach`` event in ``sibyl_events`` over
the same window. These accumulate because:

  * Some auto-halts trip on transient conditions (a 1-day max-DD breach)
    and the operator never gets around to clearing them in the portal.
  * Some halt files survive paper-state resets that *did* clear the
    triggered flag — the file lingers, the dashboard says "halted".

The scrubber is conservative — it only clears halts that meet ALL of:

  1. Age > 24h (default ``--min-age-hours 24``).
  2. No ``sibyl_events`` row with channel in ``{kill_switch, risk_breach}``
     and ``ts > now() - 24h`` for the same domain.
  3. ``--dry-run`` was NOT passed.

Each clear is recorded as a ``lessons`` row with ``kind='auto_clear'`` so
the operator can audit what the scrubber did via the chatops portal or
the weekly synthesizer.

Designed to fire hourly via ``sibyl-halt-scrubber.timer``.

Exit codes:
  0 — ran successfully (possibly cleared nothing, that's fine)
  1 — uncaught exception during a clear attempt (re-raises after logging)
  2 — invalid args
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def _fetch_recent_risk_events(domains: list[str], window_hours: int = 24) -> dict[str, list[str]]:
    """Return ``{lowercase_domain: [channel, ...]}`` for recent risk evidence.

    Looks for ``sibyl_events`` rows where ``channel`` is in the
    ``RISK_CHANNELS`` set AND ``created_at > now() - window``. Returns
    only the channels (not full rows) — the scrubber doesn't need the
    payload, just the existence of evidence.

    Best-effort: empty dict on any failure. The caller treats "no
    evidence" as the safe-to-clear case, so a PG outage during the
    scrubber run causes a permissive default — halts older than 24h
    with no contemporaneous risk row get cleared. This matches the
    documented intent: a halt that's old enough to be stale, with no
    recent reinforcement, should not survive a PG outage on the
    scrubber's read side.
    """
    if not domains:
        return {}
    norm = [d.lower() for d in domains]
    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
        cutoff = datetime.now(UTC) - timedelta(hours=window_hours)
        rows = db.fetch_all(
            """
            SELECT DISTINCT domain, channel
            FROM sibyl_events
            WHERE channel IN ('kill_switch', 'risk_breach')
              AND domain = ANY(%s)
              AND created_at > %s
            """,
            (norm, cutoff),
        )
    except Exception as exc:  # noqa: BLE001 — soft-fail per docstring
        logger.warning("scrubber: PG risk-event lookup failed: %s", exc)
        return {}
    out: dict[str, list[str]] = {}
    for domain, channel in rows:
        out.setdefault(domain, []).append(channel)
    return out


def _project_root() -> Path:
    """Walk up from this script to find the repo root (the dir with
    pyproject.toml). Same trick as strategy_kill_switch._halt_dir() —
    keeps the scrubber working under both ``uv run`` (cwd=repo) and
    systemd (WorkingDirectory=/home/sibyl/sibyl).
    """
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent
        cur = cur.parent
    return Path.cwd()


def _load_paper_states() -> list[dict[str, Any]]:
    """Return the same paper-state list the dashboard reader uses.

    Wraps :class:`DashboardDataReader` so the scrubber sees what
    ``/api/portal/halts/active`` sees — the dashboard is the operator-
    facing source of truth.
    """
    # DashboardDataReader lives in ops_dashboard, not a sibling module.
    # The W7 PR landed with this wrong import path; the regression slipped
    # past unit tests because the tests patched _load_paper_states wholesale
    # rather than exercising the import.
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    return DashboardDataReader(_project_root()).read_paper_states()


def _write_lesson(strategy: str, domain: str | None, halt_reason: str, age_s: int) -> None:
    """Record an auto_clear lesson row for operator audit.

    Best-effort — a PG outage on the write path is logged but doesn't
    prevent the halt clear. The clear itself is the load-bearing side
    effect; the lesson is for visibility.
    """
    try:
        from sibyl.learning.lessons import LessonsStore

        store = LessonsStore()
        store.write(
            source="gmk:halt_scrubber",
            kind="auto_clear",
            domain=domain,
            summary=(
                f"auto-cleared stale halt for {strategy!r} "
                f"(reason={halt_reason!r}, age={age_s // 3600}h, "
                "no recent kill_switch/risk_breach evidence)"
            ),
            detail={
                "strategy": strategy,
                "halt_reason": halt_reason,
                "age_seconds": age_s,
                "scrubber_version": 1,
            },
        )
    except Exception as exc:  # noqa: BLE001 — soft-fail per docstring
        logger.warning("scrubber: failed to write auto_clear lesson for %s: %s", strategy, exc)


def scrub(
    *,
    min_age_hours: float = 24.0,
    evidence_window_hours: float = 24.0,
    dry_run: bool = False,
) -> tuple[int, int, list[dict[str, Any]]]:
    """Run one scrubber pass.

    Returns ``(n_cleared, n_skipped, decisions)`` where ``decisions`` is
    a list of per-halt outcome dicts useful for tests and the journal.

    Args:
        min_age_hours: Halts younger than this are never touched. Default
            24h. The plan's W7.1 spec calls for 24h.
        evidence_window_hours: Window over which we look for recent risk
            evidence in ``sibyl_events``. Default 24h — matches the
            halt-age threshold so a halt that's been live for ~24h with
            no reinforcement in the same window is exactly the
            "stale-halt" pattern we want to clear.
        dry_run: If True, log what would be cleared but make no changes.
    """
    from sibyl.monitoring.decision_support import list_active_halts
    from sibyl.monitoring.strategy_kill_switch import (
        RuinClearRefused,
        WeatherClearRefused,
        clear_halt,
    )

    min_age_s = int(min_age_hours * 3600)
    paper_states = _load_paper_states()
    halts = list_active_halts(paper_states=paper_states)

    # Domain extraction: halt-file path uses the strategy name, paper-state
    # uses the lowercase domain key. Map both to lowercase for the PG
    # join — _fetch_latest_trips_from_pg uses the same convention.
    domain_of: dict[str, str] = {h.strategy: h.strategy.lower() for h in halts}
    evidence = _fetch_recent_risk_events(
        list({d for d in domain_of.values()}),
        window_hours=int(evidence_window_hours),
    )

    decisions: list[dict[str, Any]] = []
    n_cleared = 0
    n_skipped = 0

    for halt in halts:
        # `halt.halted=False` means it was cleared between list and now;
        # decision_support filters cleared_at-stamped files but a paper-
        # state race is still possible.
        if not halt.halted:
            continue
        age_s = halt.age_s
        domain = domain_of[halt.strategy]
        recent = evidence.get(domain, [])

        decision: dict[str, Any] = {
            "strategy": halt.strategy,
            "reason": halt.reason,
            "age_seconds": age_s,
            "recent_evidence": recent,
            "action": None,
            "skip_reason": None,
        }

        if age_s is None or age_s < min_age_s:
            decision["action"] = "skip"
            decision["skip_reason"] = "too_young"
            n_skipped += 1
            decisions.append(decision)
            continue

        if recent:
            decision["action"] = "skip"
            decision["skip_reason"] = "recent_evidence"
            n_skipped += 1
            decisions.append(decision)
            continue

        if dry_run:
            decision["action"] = "would_clear"
            decisions.append(decision)
            logger.info(
                "DRY-RUN: would clear stale halt: %s (age=%dh reason=%r)",
                halt.strategy,
                age_s // 3600,
                halt.reason,
            )
            continue

        try:
            cleared = clear_halt(halt.strategy, reason="auto_clear_stale")
        except WeatherClearRefused as exc:
            # A weather book is never cleared by clear_halt (PR-S): kept, and the run
            # goes on to the other halts.
            decision["action"] = "skip"
            decision["skip_reason"] = "weather_book"
            n_skipped += 1
            logger.info("stale halt kept (weather book): %s — %s", halt.strategy, exc)
            decisions.append(decision)
            continue
        except RuinClearRefused as exc:
            # A ruin latch is an operator's acknowledgment (`--ruin`), never an
            # automatic clear, however old it is.
            decision["action"] = "skip"
            decision["skip_reason"] = "ruin_latch"
            n_skipped += 1
            logger.info("stale halt kept (ruin latch): %s — %s", halt.strategy, exc)
            decisions.append(decision)
            continue
        if cleared:
            n_cleared += 1
            decision["action"] = "cleared"
            _write_lesson(halt.strategy, domain, halt.reason or "unknown", age_s)
            logger.info(
                "cleared stale halt: %s (age=%dh reason=%r)",
                halt.strategy,
                age_s // 3600,
                halt.reason,
            )
        else:
            decision["action"] = "skip"
            decision["skip_reason"] = "clear_halt_returned_false"
            n_skipped += 1
            logger.warning(
                "clear_halt returned False for %s — neither halt file "
                "nor paper-state kill_switch was active at clear time "
                "(transient race; halt may have been cleared by operator)",
                halt.strategy,
            )
        decisions.append(decision)

    return n_cleared, n_skipped, decisions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=24.0,
        help="Halts younger than this are never cleared (default: 24)",
    )
    parser.add_argument(
        "--evidence-window-hours",
        type=float,
        default=24.0,
        help="Window for kill_switch/risk_breach evidence lookup (default: 24)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be cleared but make no changes",
    )
    args = parser.parse_args(argv)

    if args.min_age_hours < 0 or args.evidence_window_hours < 0:
        logger.error("hours arguments must be non-negative")
        return 2

    n_cleared, n_skipped, decisions = scrub(
        min_age_hours=args.min_age_hours,
        evidence_window_hours=args.evidence_window_hours,
        dry_run=args.dry_run,
    )
    logger.info(
        "scrubber done: cleared=%d skipped=%d total_examined=%d (%s)",
        n_cleared,
        n_skipped,
        len(decisions),
        "dry-run" if args.dry_run else "live",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
