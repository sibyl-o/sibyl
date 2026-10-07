#!/usr/bin/env python3
"""Re-score ONE weather v3 round at its own as_of, scores only (ADR-026 amendment
2026-10-07: round 1 is re-scored under the G2 rest cell).

    python scripts/weather_rescore_round.py --as-of 2026-10-05T06:44:27.793532+00:00 --dry-run
    python scripts/weather_rescore_round.py --as-of 2026-10-05T06:44:27.793532+00:00

1. The round must already exist: the state file holds its family matrix under --as-of.
   Nothing here creates a round.
2. ``--dry-run`` computes, in process and read-only, the matrix the re-run WOULD record
   and reports its max-stat crit and digest count, plus the command. It writes nothing.
3. Otherwise:
   - back up the state file (a copy whose sha256 is verified);
   - run the round script at --as-of with ``--skip-promote`` and WITHOUT
     ``--register-weather-family``: no family run, no verdict, no registration, so K and
     the trial count do not move;
   - re-read the state and verify that the matrix covers ``--expect-digests`` θ, that
     every θ's record at as_of agrees with it (G2 judges it by maxstat, never the
     Bonferroni fallback), and that its crit is within ``--crit-tol`` of ``--expect-crit``.
   Any failure exits non-zero and prints the restore command.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def matrix_crit(matrix: dict[str, Any], round_at: str) -> tuple[float, int]:
    """G2's max-stat crit for one round's matrix (the gate's own resample), and its
    digest count."""
    from sibyl.research import weather_paired_gate as pg
    from sibyl.research import weather_predictor as wp

    fm = pg._dated_matrix(pg.parse_matrix(matrix))
    if fm is None:
        raise ValueError("the matrix does not parse")
    keys = [e[0] for e in fm.events]
    spec = pg.PAIRED_GATE_V1
    idx = pg.bootstrap_indices(
        pg.bootstrap_seed(wp.FAMILY_TAG, round_at, keys, spec), len(keys), spec.n_boot
    )
    _bounds, crit, _live = pg.maxstat_bounds(fm, idx, spec)
    return crit, len(fm.b_ch)


def would_be_matrix(tournament: Any, as_of: str, window_days: int) -> dict[str, Any] | str:
    """The matrix the round script's ``record_family_matrix`` would record at ``as_of``,
    computed the same way (the latest roster registration, every reproducible family θ),
    without writing it."""
    from sibyl.models.registry import ModelRegistry
    from sibyl.research import weather_fitness as wf
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import _parse_utc

    stamps = [
        (at, spec.registered_at)
        for spec in tournament.list_challengers(active_only=True)
        if getattr(spec, "predictor", None) is not None
        and (at := _parse_utc(getattr(spec, "registered_at", None))) is not None
    ]
    if not stamps:
        return "no family θ on the roster"
    registry = getattr(tournament, "trials_registry", None) or ModelRegistry()
    return wf.score_family_round(
        predictors=wp.family_predictors(registry),
        registered_at=max(stamps)[1],
        as_of=as_of,
        window_days=window_days,
    )


def disagreements(tournament: Any, key: str) -> list[str]:
    """Each θ whose record at ``key`` the round's matrix cannot carry (the reason G2 would
    fall back to Bonferroni for it). Empty means every θ is judged by maxstat."""
    from sibyl.research import weather_paired_gate as pg
    from sibyl.research.tournament import _utc_round_at

    matrix = pg._dated_matrix(pg.parse_matrix(tournament.state.family_matrices.get(key)))
    k, family_digests = tournament._family_evidence()
    out = []
    for name, entry in sorted(tournament.state.challengers.items()):
        digest = (entry or {}).get("predictor_digest")
        if not digest:
            continue
        records = [r for r in tournament.rounds_for(name) if _utc_round_at(r.round_at) == key]
        if not records:
            out.append(f"{name}: no record at {key}")
            continue
        events = pg.parse_paired(records[-1].paired)
        if events is None:
            out.append(f"{name}: no usable paired record")
            continue
        events = tuple(e for e in events if pg.parse_target_date(e.key) is not None)
        problem = pg._matrix_problem(matrix, events, digest, k or 0, family_digests)
        if problem is not None:
            out.append(f"{name}: {problem}")
    return out


def round_command(as_of: str, window_days: int) -> list[str]:
    """The round script, at ``as_of``, scores only. Never ``--register-weather-family``."""
    return [
        sys.executable,
        str(REPO / "scripts" / "tournament_round.py"),
        "--domain",
        "weather",
        "--all-active",
        "--window-days",
        str(window_days),
        "--as-of",
        as_of,
        "--skip-promote",
    ]


def main(
    argv: list[str] | None = None,
    *,
    tournament: Any = None,
    runner: Callable[[list[str]], int] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--as-of", required=True, help="The round's round_at, as stored.")
    p.add_argument("--window-days", type=int, default=7)
    p.add_argument("--expect-digests", type=int, default=12)
    p.add_argument("--expect-crit", type=float, default=2.0)
    p.add_argument("--crit-tol", type=float, default=0.1)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)

    from sibyl.research.tournament import _utc_round_at

    key = _utc_round_at(args.as_of)
    if key is None:
        print(f"REFUSED: --as-of {args.as_of!r} is not an ISO-8601 instant", file=sys.stderr)
        return 2
    if tournament is None:
        from sibyl.research.tournament_registry import get_tournament

        tournament = get_tournament("weather")
    state_path = Path(tournament.state_path)
    if key not in tournament.state.family_matrices:
        print(f"REFUSED: no recorded round at {key} in {state_path}", file=sys.stderr)
        return 2
    crit_before, n_before = matrix_crit(tournament.state.family_matrices[key], key)
    print(f"[rescore] {key}: recorded matrix {n_before} θ, crit {crit_before:.4f}")
    cmd = round_command(key, args.window_days)

    if args.dry_run:
        m = would_be_matrix(tournament, key, args.window_days)
        if isinstance(m, str):
            print(f"[rescore] DRY RUN: no matrix would be recorded: {m}", file=sys.stderr)
            return 1
        crit, n = matrix_crit(m, key)
        print(f"[rescore] DRY RUN: the re-run would record {n} θ, crit {crit:.4f}")
        print(f"[rescore] DRY RUN: would back up {state_path} and run: {' '.join(cmd)}")
        return 0

    stamp = now().strftime("%Y%m%dT%H%M%SZ")
    backup = state_path.with_name(f"{state_path.stem}.pre-rescore-{stamp}{state_path.suffix}")
    shutil.copy2(state_path, backup)
    if _sha256(backup) != _sha256(state_path):
        print(f"FAILED: the backup {backup} does not match the state file", file=sys.stderr)
        return 1
    print(f"[rescore] backed up to {backup} (sha256 {_sha256(backup)[:16]})")
    restore = f"cp {backup} {state_path}"

    rc = (runner or (lambda c: subprocess.run(c, check=False).returncode))(cmd)
    if rc != 0:
        print(f"FAILED: the round exited {rc}. Restore: {restore}", file=sys.stderr)
        return 1

    tournament.state = type(tournament.state).load(state_path)
    matrix = tournament.state.family_matrices.get(key)
    if matrix is None:
        print(f"FAILED: no matrix at {key} after the run. Restore: {restore}", file=sys.stderr)
        return 1
    crit, n = matrix_crit(matrix, key)
    problems = disagreements(tournament, key)
    print(f"[rescore] {key}: re-scored matrix {n} θ, crit {crit:.4f}")
    failed = []
    if n != args.expect_digests:
        failed.append(f"{n} digests, expected {args.expect_digests}")
    if not abs(crit - args.expect_crit) <= args.crit_tol:
        failed.append(f"crit {crit:.4f}, expected {args.expect_crit} ± {args.crit_tol}")
    failed += problems
    if failed:
        print(f"FAILED: {'; '.join(failed)}. Restore: {restore}", file=sys.stderr)
        return 1
    print("[rescore] OK: every θ's record agrees with the matrix (maxstat)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
