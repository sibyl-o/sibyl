#!/usr/bin/env python3
"""Re-score ONE recorded weather v3 round at its own as_of, scores only (ADR-026 amendment
2026-10-07: round 1 is re-scored under the G2 rest cell).

    python scripts/weather_rescore_round.py --as-of 2026-10-05T06:44:27.793532+00:00 --dry-run
    python scripts/weather_rescore_round.py --as-of 2026-10-05T06:44:27.793532+00:00

It REFUSES (exit 2), before writing anything, unless all of these hold:
- the round exists: the state holds its family matrix under --as-of;
- no later round ran: no matrix key and no round record is newer than --as-of;
- the weekly round's unit (``sibyl-tournament-round@weather``, USER scope) is visible to
  this user's manager and is neither active nor activating;
- no other re-score holds the lock beside the state file (real runs only);
- the family evidence is read from the production registry: K and the digest count are
  ``--expect-digests``, and unreadable evidence is refused, never read as ``k or 0``;
- the round would not refuse (its own baseline check, ``baseline_refusal``);
- no pre-rescore backup exists (a backup is never overwritten).

``--dry-run`` is a full rehearsal that writes nothing. It runs every guard above, computes
the matrix the re-run WOULD record, applies the matrix checks below to it, and exits 1 on
any mismatch.

A real run backs up the state file (exclusive create, sha256 verified), prints the
ABSOLUTE restore command BEFORE the first mutation, then runs ``tournament_round.py
--scores-only`` at --as-of: no registration, no research-queue drain, no prune, no
promotion, and nothing archived. Then it verifies:
- the matrix: its digests are the registered family's (``--expect-digests`` of them), its
  max-stat crit is within ``--crit-tol`` of ``--expect-crit``, and it equals the PERSISTED
  round (the same events, and every b_base, cell count and θ row) except the events whose
  cell count grew by exactly one (the missing leg's rest cell);
- every θ of the matrix: its LAST record at --as-of is scored and G2 judges it by
  maxstat (``round_lower_bound``), never the Bonferroni fallback;
- the baseline has a scored record at --as-of;
- the run skipped nothing for a scorer or record failure.
ANY failure, an exception included, prints the restore command again and exits 1.

The re-score is NOT transactional across the records and the matrix: the restore is the
recovery. The PG archive is not rewritten: the round's ``family_run`` row in
``research_verdicts`` keeps its original judgement, and the state file is authoritative for
the streak.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
UNIT = "sibyl-tournament-round@weather.service"
#: The run's skip reasons that mean a θ was not re-scored (``tournament_round.py``).
FAIL_SKIPS = ("scorer_failed", "record_failed")
PG_NOT_REWRITTEN = (
    "[rescore] The PG archive is NOT rewritten: the round's family_run row in "
    "research_verdicts keeps its original judgement; the state file is authoritative for "
    "the streak."
)


def guard_ok(name: str, observed: str) -> None:
    """One passing guard, with what it observed (every guard prints one, before any write)."""
    print(f"[rescore] guard {name}: ok ({observed})")


class Refused(Exception):
    """A precondition does not hold. Nothing has been written, except a real run's empty
    lock file."""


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


def would_be_matrix(
    tournament: Any, as_of: str, window_days: int, db: Any = None
) -> dict[str, Any] | str:
    """The matrix the round script's ``record_family_matrix`` would record at ``as_of``,
    computed the same way (the latest roster registration, every reproducible family θ of
    the registry), without writing it."""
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
    return wf.score_family_round(
        predictors=wp.family_predictors(tournament.trials_registry),
        registered_at=max(stamps)[1],
        as_of=as_of,
        window_days=window_days,
        db=db,
    )


def _production_registry() -> Any:
    try:
        from sibyl.models.registry import ModelRegistry

        return ModelRegistry()
    except Exception as exc:  # noqa: BLE001 — no registry is unreadable evidence
        raise Refused(f"the production registry cannot be built: {exc}") from exc


def family_evidence(tournament: Any, expect: int) -> tuple[int, frozenset[str]]:
    """K and the family's digests, read through the tournament's own
    ``_family_evidence`` from its attached registry. Unreadable evidence is refused."""
    k, digests = tournament._family_evidence()
    if k is None or digests is None:
        n = None if digests is None else len(digests)
        raise Refused(f"the family evidence is unreadable (K={k}, digests={n})")
    if k != expect or len(digests) != expect:
        raise Refused(f"the family has K={k} and {len(digests)} digests, expected {expect}")
    guard_ok("family evidence", f"K={k}, {len(digests)} digests")
    return k, digests


def guard_later_rounds(tournament: Any, key: str) -> None:
    """Refuse when any matrix or round record is newer than the round re-scored."""
    from sibyl.research.tournament import _utc_round_at

    stamps = [
        *tournament.state.family_matrices,
        *(r.get("round_at") for r in tournament.state.rounds),
    ]
    later = sorted({at for s in stamps if (at := _utc_round_at(s)) is not None and at > key})
    if later:
        raise Refused(f"a later round already ran ({later[-1]}): {key} is not re-scored now")
    guard_ok("later rounds", f"none after {key}; {len(stamps)} round stamps examined")


def read_unit_state(unit: str = UNIT) -> tuple[str, str, str]:
    """The weekly round unit's (LoadState, ActiveState, SubState) in THIS user's manager,
    or empty strings when it cannot be read."""
    try:
        out = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                "-p",
                "LoadState",
                "-p",
                "ActiveState",
                "-p",
                "SubState",
                unit,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", "", ""
    props = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    return props.get("LoadState", ""), props.get("ActiveState", ""), props.get("SubState", "")


def guard_unit(read_state: Callable[[], tuple[str, str, str]]) -> None:
    """Refuse unless the unit is LOADED in this manager and inactive or failed. A unit
    the manager cannot see reads ``ActiveState=inactive`` too (``LoadState=not-found``,
    measured on gmk 2026-10-07), so inactive alone proves nothing."""
    load, active, sub = read_state()
    seen = f"{UNIT} LoadState={load or '?'} ActiveState={active or '?'} SubState={sub or '?'}"
    if load != "loaded":
        raise Refused(
            f"the weekly round unit is not visible to this user's manager ({seen}): run "
            "this as the user whose systemd --user runs the weekly round"
        )
    if active not in ("inactive", "failed"):
        raise Refused(f"the weekly round unit may be running ({seen})")
    guard_ok("unit", seen)


@contextlib.contextmanager
def exclusive_lock(state_path: Path) -> Iterator[None]:
    """An exclusive lock on a file beside the state, held for the whole run. Its name
    matches the state files' ignore rule, so it never dirties the checkout."""
    lock = state_path.with_name(f"{state_path.stem}.rescore-lock.json")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Refused(f"another re-score holds {lock}") from exc
        guard_ok("lock", f"held exclusively: {lock}")
        yield
    finally:
        os.close(fd)


def baseline_refused(tournament: Any) -> str | None:
    """The round's own baseline check (``tournament_round.baseline_refusal``)."""
    name = "_rescore_tournament_round"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, REPO / "scripts" / "tournament_round.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod  # its dataclasses resolve their annotations through it
        spec.loader.exec_module(mod)
    refusal = sys.modules[name].baseline_refusal(tournament, "weather")
    return None if refusal is None else str(refusal["detail"])


def pin_to_persisted(new: dict[str, Any], persisted: dict[str, Any]) -> tuple[list[str], list[str]]:
    """How the re-scored matrix differs from the persisted round beyond the rest cell,
    and the events the rest cell changed. The event set and the digest set must be the
    persisted ones; each event's b_base, cell count and every θ's Brier must be equal,
    except an event whose cell count grew by exactly one."""
    old_events = {e[0]: i for i, e in enumerate(persisted["events"])}
    new_events = {e[0]: i for i, e in enumerate(new["events"])}
    if set(old_events) != set(new_events):
        added, dropped = (
            sorted(set(new_events) - set(old_events)),
            sorted(set(old_events) - set(new_events)),
        )
        return [f"the event set changed: added {added}, dropped {dropped}"], []
    if set(new["b_ch"]) != set(persisted["b_ch"]):
        return ["the matrix's digests are not the persisted round's"], []
    failed, grew = [], []
    for key, i in sorted(old_events.items()):
        j = new_events[key]
        _k, b_old, n_old = persisted["events"][i]
        _k, b_new, n_new = new["events"][j]
        if n_new == n_old + 1:
            grew.append(key)
            continue
        if (b_new, n_new) != (b_old, n_old):
            failed.append(f"{key}: b_base {b_old} -> {b_new}, cells {n_old} -> {n_new}")
            continue
        moved = sorted(
            d[:12] for d in persisted["b_ch"] if persisted["b_ch"][d][i] != new["b_ch"][d][j]
        )
        if moved:
            failed.append(f"{key}: the Brier of {len(moved)} θ moved ({', '.join(moved)})")
    return failed, grew


def matrix_checks(
    matrix: dict[str, Any],
    key: str,
    digests: frozenset[str],
    persisted: dict[str, Any],
    args: argparse.Namespace,
) -> tuple[list[str], float]:
    crit, n = matrix_crit(matrix, key)
    failed = []
    if n != args.expect_digests:
        failed.append(f"{n} digests, expected {args.expect_digests}")
    if set(matrix["b_ch"]) != set(digests):
        failed.append("the matrix's digests are not the registered family's")
    if not abs(crit - args.expect_crit) <= args.crit_tol:
        failed.append(f"crit {crit:.4f}, expected {args.expect_crit} ± {args.crit_tol}")
    pinned, grew = pin_to_persisted(matrix, persisted)
    failed += pinned
    print(f"[rescore] the rest cell changed {len(grew)} event(s): {', '.join(grew) or 'none'}")
    return failed, crit


def record_checks(tournament: Any, key: str, k: int, digests: frozenset[str]) -> list[str]:
    """Every θ of the round's matrix: its LAST record at ``key`` (``rounds_for`` reads a
    re-run's last record) is scored and G2 judges it by maxstat. The baseline: a scored
    record at ``key``."""
    from sibyl.research import weather_paired_gate as pg
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import _utc_round_at

    matrix = pg._dated_matrix(pg.parse_matrix(tournament.state.family_matrices.get(key)))
    if matrix is None:
        return [f"no usable matrix at {key}"]
    out, judged = [], set()
    for name, entry in sorted(tournament.state.challengers.items()):
        digest = (entry or {}).get("predictor_digest")
        if not isinstance(digest, str) or digest not in matrix.b_ch:
            continue
        judged.add(digest)
        records = [r for r in tournament.rounds_for(name) if _utc_round_at(r.round_at) == key]
        if not records:
            out.append(f"{name}: no record at {key}")
            continue
        record = records[-1]
        events = pg.parse_paired(record.paired)
        if record.ic is None or events is None:
            out.append(f"{name}: no scored paired record at {key}")
            continue
        bound = pg.round_lower_bound(
            tuple(e for e in events if pg.parse_target_date(e.key) is not None),
            matrix,
            digest=digest,
            k=k,
            spec=pg.PAIRED_GATE_V1,
            family_tag=wp.FAMILY_TAG,
            round_at=key,
            family_digests=digests,
        )
        if bound.method != "maxstat":
            out.append(f"{name}: G2 judges it by {bound.method}: {bound.detail}")
    if unjudged := sorted(d[:12] for d in set(matrix.b_ch) - judged):
        out.append(f"{len(unjudged)} θ of the matrix have no roster entry ({', '.join(unjudged)})")
    for name in tournament.baseline_names():
        if not any(
            _utc_round_at(r.round_at) == key and r.ic is not None
            for r in tournament.rounds_for(name)
        ):
            out.append(f"{name}: the baseline has no scored record at {key}")
    return out


def skipped_failures(stdout: str) -> list[str]:
    """The run's skips for a scorer or record failure, from its final JSON line."""
    for line in reversed(stdout.strip().splitlines()):
        try:
            summary = json.loads(line)
        except ValueError:
            continue
        if not isinstance(summary, dict) or "skip_reasons" not in summary:
            continue
        reasons = summary["skip_reasons"] or {}
        return [f"{n} θ skipped: {r}" for r, n in sorted(reasons.items()) if r in FAIL_SKIPS]
    return ["the round printed no summary line"]


def round_command(as_of: str, window_days: int) -> list[str]:
    """The round script at ``as_of``, scores only (it refuses a registration)."""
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
        "--scores-only",
    ]


def _run(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    return proc.returncode, proc.stdout


def main(
    argv: list[str] | None = None,
    *,
    tournament: Any = None,
    registry: Any = None,
    runner: Callable[[list[str]], tuple[int, str]] | None = None,
    unit_state: Callable[[], tuple[str, str, str]] = read_unit_state,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    db: Any = None,
) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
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
    try:
        if tournament is None:
            from sibyl.research.tournament_registry import get_tournament

            tournament = get_tournament("weather")
        if tournament.trials_registry is None:
            tournament.trials_registry = (
                registry if registry is not None else _production_registry()
            )
        state_path = Path(tournament.state_path).resolve()
        if args.dry_run:
            print("[rescore] guard lock: skipped (a dry run takes no lock and writes nothing)")
            return _rescore(args, key, tournament, state_path, runner, unit_state, now, db)
        with exclusive_lock(state_path):
            return _rescore(args, key, tournament, state_path, runner, unit_state, now, db)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


def _rescore(
    args: argparse.Namespace,
    key: str,
    tournament: Any,
    state_path: Path,
    runner: Callable[[list[str]], tuple[int, str]] | None,
    unit_state: Callable[[], tuple[str, str, str]],
    now: Callable[[], datetime],
    db: Any,
) -> int:
    # Read under the lock: the state the tournament loaded at construction may predate it.
    tournament.state = type(tournament.state).load(state_path)
    recorded = sorted(tournament.state.family_matrices)
    if key not in recorded:
        raise Refused(f"no recorded round at {key} in {state_path} (recorded: {recorded})")
    guard_ok("round", f"a matrix recorded at {key}")
    guard_later_rounds(tournament, key)
    guard_unit(unit_state)
    k, digests = family_evidence(tournament, args.expect_digests)
    if (refusal := baseline_refused(tournament)) is not None:
        raise Refused(f"the round would refuse: {refusal}")
    guard_ok("baseline_refusal", "None")
    pattern = f"{state_path.stem}.pre-rescore-*"
    if existing := sorted(state_path.parent.glob(pattern)):
        raise Refused(f"a pre-rescore backup already exists: {existing[0]}")
    guard_ok("backup", f"no {pattern} in {state_path.parent}")
    persisted = copy.deepcopy(tournament.state.family_matrices[key])
    crit_before, n_before = matrix_crit(persisted, key)
    print(f"[rescore] {key}: recorded matrix {n_before} θ, crit {crit_before:.4f}; K={k}")
    cmd = round_command(key, args.window_days)

    if args.dry_run:
        m = would_be_matrix(tournament, key, args.window_days, db=db)
        if isinstance(m, str):
            print(f"[rescore] DRY RUN FAILED: no matrix would be recorded: {m}", file=sys.stderr)
            return 1
        failed, crit = matrix_checks(m, key, digests, persisted, args)
        print(f"[rescore] DRY RUN: the re-run would record {len(m['b_ch'])} θ, crit {crit:.4f}")
        if failed:
            print(f"[rescore] DRY RUN FAILED: {'; '.join(failed)}", file=sys.stderr)
            return 1
        print(f"[rescore] DRY RUN OK: a real run backs up {state_path} and runs: {' '.join(cmd)}")
        print(PG_NOT_REWRITTEN)
        return 0

    backup = state_path.with_name(
        f"{state_path.stem}.pre-rescore-{now().strftime('%Y%m%dT%H%M%SZ')}{state_path.suffix}"
    )
    restore = f"cp {backup} {state_path}"
    try:
        fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError as exc:
        raise Refused(f"a pre-rescore backup already exists: {backup}") from exc
    with os.fdopen(fd, "wb") as fh:
        fh.write(state_path.read_bytes())
    if _sha256(backup) != _sha256(state_path):
        print(f"FAILED: the backup {backup} does not match the state file", file=sys.stderr)
        return 1
    print(f"[rescore] backed up to {backup} (sha256 {_sha256(backup)[:16]})")
    print(f"[rescore] to restore: {restore}")

    try:
        rc, stdout = (runner or _run)(cmd)
        if rc != 0:
            print(f"FAILED: the round exited {rc}. Restore: {restore}", file=sys.stderr)
            return 1
        tournament.state = type(tournament.state).load(state_path)
        matrix = tournament.state.family_matrices.get(key)
        if matrix is None:
            print(f"FAILED: no matrix at {key} after the run. Restore: {restore}", file=sys.stderr)
            return 1
        failed, crit = matrix_checks(matrix, key, digests, persisted, args)
        failed += record_checks(tournament, key, k, digests)
        failed += skipped_failures(stdout)
        print(f"[rescore] {key}: re-scored matrix {len(matrix['b_ch'])} θ, crit {crit:.4f}")
        if failed:
            print(f"FAILED: {'; '.join(failed)}. Restore: {restore}", file=sys.stderr)
            return 1
    except Exception as exc:  # noqa: BLE001 — every failure after the backup names the restore
        print(f"FAILED: {type(exc).__name__}: {exc}. Restore: {restore}", file=sys.stderr)
        return 1
    print("[rescore] OK: every θ's last record agrees with the matrix (maxstat)")
    print(PG_NOT_REWRITTEN)
    return 0


if __name__ == "__main__":
    sys.exit(main())
