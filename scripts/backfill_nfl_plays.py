#!/usr/bin/env python3
"""Restore NFL play-by-play for seasons the games-cascade destroyed.

WHY THIS EXISTS
---------------
On 2026-08-01 production held, at rest::

    season | games | plays
    2026   | 272   | 0
    2025   | 285   | 0
    2024   | 285   | 49,492
    2023   | 285   | 49,665

``ingest_current_season.R`` replaces a season's ``games`` rows with
DELETE-then-insert, and ``schema.sql`` declares
``plays.game_id REFERENCES games(game_id) ON DELETE CASCADE``. Because
``sibyl ingest nfl all`` ran the pbp script BEFORE the schedule script, every
weekly run loaded ~50k plays and then cascade-deleted them two minutes later.
Steady state for any season still being re-ingested: ``plays`` = 0. That zeroed
the entire EPA / success-rate / explosive-play / third-down feature family
(``play_features.py``, ``opponent_features.py``) for both current seasons.

The ordering fix (``ingest_cli.NFL_ALL_INGEST_SCRIPTS``) and the guard fix
(``domains/nfl/ingestion/_safe_replace.R``) stop the bleed. They do not bring
back what is already gone. This script does that.

WHAT IT DOES
------------
Per named season, in order:

  1. Reads the CURRENT ``games`` / ``plays`` counts (read-only).
  2. Preflight — refuses a season with zero ``games`` rows, because ``plays``
     has an FK to ``games``: with no parents the insert cannot succeed. Run
     ``sibyl ingest nfl schedule --season N`` first for such a season.
  3. Runs ``Rscript ingest_pbp.R --season N``. Note it invokes the pbp script
     ONLY — never the schedule script, which is the one that cascades.
  4. Re-reads the counts and applies an ACCEPTANCE CHECK. An ingest that exits 0
     having written nothing is precisely the failure mode that produced this
     defect, so exit status is not the signal — row counts are. A season passes
     only if ``plays > 0`` AND ``plays / games >= --min-plays-per-game``
     (default 100; the 2024 baseline is 49,492 / 285 = 173.7).

Idempotent: the underlying ingest replaces a season wholesale, so re-running is
safe and converges. Exit code is non-zero if ANY season fails acceptance (and if
no season was attempted at all).

USAGE
-----
Dry run first — reports current state and the exact commands, touches nothing::

    uv run python scripts/backfill_nfl_plays.py --seasons 2025,2026 --dry-run

Then, for real::

    uv run python scripts/backfill_nfl_plays.py --seasons 2025,2026

Verify only, no ingest (e.g. the morning after)::

    uv run python scripts/backfill_nfl_plays.py --seasons 2025,2026 --verify-only

Optional machine-readable artifact::

    uv run python scripts/backfill_nfl_plays.py --seasons 2025,2026 --json data/nfl_backfill.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger("backfill_nfl_plays")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INGESTION_DIR = PROJECT_ROOT / "src" / "sibyl" / "domains" / "nfl" / "ingestion"
PBP_SCRIPT = INGESTION_DIR / "ingest_pbp.R"

# nflfastR's play-by-play archive starts at 1999; anything outside a sane window
# is a typo, not a request.
MIN_SEASON = 1999
MAX_SEASON = 2100

# 2024 actuals: 49,492 plays / 285 games = 173.7 plays per game. 100 leaves ample
# room for a season still in progress (which has fewer *games*, so the RATIO
# holds) while still failing a one-week partial load.
DEFAULT_MIN_PLAYS_PER_GAME = 100.0


@dataclass(frozen=True)
class SeasonCounts:
    """Row counts for one season. Cents-style: integers, never estimates."""

    season: int
    games: int
    plays: int

    @property
    def plays_per_game(self) -> float:
        return (self.plays / self.games) if self.games else 0.0


@dataclass(frozen=True)
class SeasonResult:
    season: int
    before: SeasonCounts
    after: SeasonCounts
    ok: bool
    reason: str


# --------------------------------------------------------------------------
# Pure logic (unit-tested without a database or Rscript)
# --------------------------------------------------------------------------


def parse_seasons(raw: str) -> list[int]:
    """``"2025, 2026"`` -> ``[2025, 2026]``. Sorted, deduped, validated."""
    out: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            season = int(token)
        except ValueError as exc:
            raise ValueError(f"not a season: {token!r}") from exc
        if not (MIN_SEASON <= season <= MAX_SEASON):
            raise ValueError(f"season out of range [{MIN_SEASON}, {MAX_SEASON}]: {season}")
        out.add(season)
    if not out:
        raise ValueError("no seasons given")
    return sorted(out)


def preflight(counts: SeasonCounts) -> tuple[bool, str]:
    """Can a pbp ingest for this season possibly succeed?"""
    if counts.games <= 0:
        return False, (
            f"season {counts.season} has 0 games rows — plays.game_id has an FK to "
            "games, so the insert cannot succeed. Run "
            f"`sibyl ingest nfl schedule --season {counts.season}` first."
        )
    return True, f"{counts.games} games rows present"


def acceptance(
    counts: SeasonCounts, min_plays_per_game: float = DEFAULT_MIN_PLAYS_PER_GAME
) -> tuple[bool, str]:
    """Did the backfill actually restore a plausible season of plays?"""
    if counts.plays <= 0:
        return False, f"season {counts.season}: 0 plays after ingest — backfill did NOT take"
    if counts.games <= 0:
        return False, f"season {counts.season}: 0 games rows, cannot judge plausibility"
    ratio = counts.plays_per_game
    if ratio < min_plays_per_game:
        return False, (
            f"season {counts.season}: {counts.plays:,} plays / {counts.games} games = "
            f"{ratio:.1f} per game, below the {min_plays_per_game:.0f} floor — "
            "looks like a partial load"
        )
    return True, (
        f"season {counts.season}: {counts.plays:,} plays / {counts.games} games = "
        f"{ratio:.1f} per game"
    )


def build_ingest_command(season: int, *, rscript: str = "Rscript") -> list[str]:
    """The pbp ingest for ONE season. Never the schedule script."""
    return [rscript, str(PBP_SCRIPT), "--season", str(season)]


def exit_code(results: list[SeasonResult]) -> int:
    """Non-zero if any season failed — and if nothing was attempted at all."""
    if not results:
        return 1
    return 0 if all(r.ok for r in results) else 1


# --------------------------------------------------------------------------
# I/O
# --------------------------------------------------------------------------


def read_counts_from_db(season: int) -> SeasonCounts:
    """Read-only ``games`` / ``plays`` counts for one season."""
    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    try:
        games_row = db.fetch_one("SELECT COUNT(*) AS n FROM games WHERE season = %s", (season,))
        plays_row = db.fetch_one(
            "SELECT COUNT(*) AS n FROM plays WHERE game_id IN "
            "(SELECT game_id FROM games WHERE season = %s)",
            (season,),
        )
    finally:
        db.close()

    def _n(row: object) -> int:
        if row is None:
            return 0
        if isinstance(row, dict):
            return int(row["n"])
        return int(row[0])  # type: ignore[index]

    return SeasonCounts(season=season, games=_n(games_row), plays=_n(plays_row))


def run_season(
    season: int,
    *,
    before: SeasonCounts,
    read_counts: Callable[[int], SeasonCounts],
    dry_run: bool,
    rscript: str = "Rscript",
    min_plays_per_game: float = DEFAULT_MIN_PLAYS_PER_GAME,
    verify_only: bool = False,
) -> SeasonResult:
    """Preflight -> (optionally) ingest -> re-read -> acceptance, for one season."""
    cmd = build_ingest_command(season, rscript=rscript)

    ok, reason = preflight(before)
    if not ok:
        logger.error("PREFLIGHT FAILED %s", reason)
        return SeasonResult(season=season, before=before, after=before, ok=False, reason=reason)
    logger.info("season %d preflight ok — %s", season, reason)

    if dry_run:
        logger.info("[dry-run] would run: %s", " ".join(cmd))
        would_ok, would_reason = acceptance(before, min_plays_per_game)
        return SeasonResult(
            season=season,
            before=before,
            after=before,
            ok=True,
            reason=(
                f"dry-run: would run `{' '.join(cmd)}`; current state "
                f"{'already passes' if would_ok else 'fails'} acceptance ({would_reason})"
            ),
        )

    if verify_only:
        after = read_counts(season)
        acc_ok, acc_reason = acceptance(after, min_plays_per_game)
        return SeasonResult(season=season, before=before, after=after, ok=acc_ok, reason=acc_reason)

    logger.info("running: %s", " ".join(cmd))
    # Hand the R script a telemetry sentinel so a silent 0-row run is visible in
    # the log even before the acceptance check reads the table back.
    tfd, telemetry_path = tempfile.mkstemp(suffix=".telemetry.json")
    os.close(tfd)
    env = {**os.environ, "SIBYL_TELEMETRY_FILE": telemetry_path}
    try:
        proc = subprocess.run(cmd, env=env)
    finally:
        try:
            text = Path(telemetry_path).read_text().strip()
            if text:
                logger.info("season %d ingest telemetry: %s", season, text)
        except OSError:
            pass
        Path(telemetry_path).unlink(missing_ok=True)

    if proc.returncode != 0:
        logger.error("season %d ingest exited %d", season, proc.returncode)

    after = read_counts(season)
    acc_ok, acc_reason = acceptance(after, min_plays_per_game)
    if proc.returncode != 0 and acc_ok:
        acc_reason += f" (NOTE: ingest exited {proc.returncode} but rows look right)"
    return SeasonResult(season=season, before=before, after=after, ok=acc_ok, reason=acc_reason)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backfill NFL play-by-play for seasons whose plays were cascade-deleted.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--seasons", required=True, help="comma-separated seasons, e.g. 2025,2026")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report current state and the exact commands; run nothing",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="skip the ingest, just apply the acceptance check to what is stored now",
    )
    parser.add_argument(
        "--min-plays-per-game",
        type=float,
        default=DEFAULT_MIN_PLAYS_PER_GAME,
        help=f"acceptance floor (default {DEFAULT_MIN_PLAYS_PER_GAME:.0f}; 2024 actual is 173.7)",
    )
    parser.add_argument("--rscript", default="Rscript", help="Rscript executable (default Rscript)")
    parser.add_argument("--json", dest="json_path", help="write a machine-readable result artifact")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.dry_run and args.verify_only:
        parser.error("--dry-run and --verify-only are mutually exclusive")

    try:
        seasons = parse_seasons(args.seasons)
    except ValueError as exc:
        parser.error(str(exc))
        return 2  # unreachable; parser.error exits

    if not PBP_SCRIPT.exists():
        logger.error("pbp ingest script not found: %s", PBP_SCRIPT)
        return 1

    logger.info(
        "backfilling NFL plays for %s%s",
        ", ".join(str(s) for s in seasons),
        " [DRY RUN]" if args.dry_run else "",
    )

    results: list[SeasonResult] = []
    for season in seasons:
        before = read_counts_from_db(season)
        logger.info(
            "season %d BEFORE: games=%d plays=%d (%.1f per game)",
            season,
            before.games,
            before.plays,
            before.plays_per_game,
        )
        result = run_season(
            season,
            before=before,
            read_counts=read_counts_from_db,
            dry_run=args.dry_run,
            rscript=args.rscript,
            min_plays_per_game=args.min_plays_per_game,
            verify_only=args.verify_only,
        )
        results.append(result)
        logger.info(
            "season %d AFTER : games=%d plays=%d — %s (%s)",
            season,
            result.after.games,
            result.after.plays,
            "PASS" if result.ok else "FAIL",
            result.reason,
        )

    code = exit_code(results)
    passed = sum(1 for r in results if r.ok)
    logger.info("%d/%d seasons passed acceptance", passed, len(results))
    for r in results:
        if not r.ok:
            logger.error("FAILED season %d: %s", r.season, r.reason)

    if args.json_path:
        payload = {
            "seasons": [
                {
                    "season": r.season,
                    "before": asdict(r.before),
                    "after": asdict(r.after),
                    "ok": r.ok,
                    "reason": r.reason,
                }
                for r in results
            ],
            "dry_run": bool(args.dry_run),
            "verify_only": bool(args.verify_only),
            "min_plays_per_game": args.min_plays_per_game,
            "exit_code": code,
        }
        Path(args.json_path).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_path).write_text(json.dumps(payload, indent=2))
        logger.info("wrote %s", args.json_path)

    return code


if __name__ == "__main__":
    sys.exit(main())
