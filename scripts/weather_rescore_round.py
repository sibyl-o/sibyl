#!/usr/bin/env python3
"""Re-score ONE recorded weather v3 round at its own as_of, scores only (ADR-026 amendment
2026-10-07: round 1 is re-scored under the G2 rest cell; amendment 2026-10-08, D1 = R:
rounds 1 and 2 are re-scored under the identity-scored incumbent, #2498).

The session (the full procedure, with every precondition and expected line, is the ops
lane's PROCEDURE_sun_mon.md; R1 = 2026-10-05T06:44:27.793532+00:00, R2 = the 2026-10-12
round's round_at as stored). Each step is a dry run first, then the real run:

    # Sun 2026-10-11, the deployed pre-#2498 code, the DEFAULT mode (G2a constants):
    python scripts/weather_rescore_round.py --as-of <R1> --dry-run      # then without it
    # Archive the backup it made, verified, never deleted (the next step refuses until then):
    install -d -m 700 ~/rescore-backups && mv -n data/research/<state>.pre-rescore-*.json \
        ~/rescore-backups/ && sha256sum ~/rescore-backups/*.json  # equal to the printed sha
    # After the 2026-10-12 round, with #2498 and this runbook deployed, under the rule:
    python scripts/weather_rescore_round.py --as-of <R1> --through <R2> \
        --rule identity-baseline --expect-crit 1.9493 --crit-tol 0.001 --dry-run
    # ... the real run, then archive its backup as above, then round 2 (its crit is the
    # dry run's, passed back with --expect-crit):
    python scripts/weather_rescore_round.py --as-of <R2> --through <R2> \
        --rule identity-baseline --dry-run

If Sunday's re-score has not printed OK before Mon ~06:30Z: STOP and escalate to the
operator. Do not improvise a re-score: after the 2026-10-12 round the default mode refuses
R1 (a later round ran); the rule cannot re-score R1 from its pre-G2a matrix (NY 09-30's
cell count would move, which the rule's pin forbids); and round 2 then refuses too
(oldest first).
Round 2 is re-scored as a re-run reads it (venue as_of None): a capture fetched after
R2's as_of can move its events, and then the bitwise pin refuses R2 (fail-closed). R2's
dry run decides.

It REFUSES (exit 2), before writing anything, unless all of these hold:
- the round exists: the state holds its family matrix under --as-of;
- no later round ran: no matrix key and no round record is newer than ``--through``
  (default: --as-of);
- the weekly round's unit (``sibyl-tournament-round@weather``, USER scope) is visible to
  this user's manager and idle (ActiveState inactive or failed, SubState dead or failed);
- the running scorer is the one the approved change assumes: the raw incumbent (G2a)
  for ``APPROVED_CHANGES``' constants, the identity-scored one under the rule (a probe);
- the round has an approved change: ``APPROVED_CHANGES``' constants, or, under
  ``--rule identity-baseline`` (#2498), a RULE read from the persisted matrix alone. The
  rule also needs the running scorer to score the incumbent through the identity θ (a
  probe), the persisted matrix to hold the identity's row, and every OLDER round to be
  under the rule already (oldest first);
- no other re-score holds the lock beside the state file (real runs only);
- the family evidence is read from the production registry: K and the digest count are
  ``--expect-digests``, and unreadable evidence is refused, never read as ``k or 0``;
- the round would not refuse (its own baseline check, ``baseline_refusal``);
- no pre-rescore backup exists beside the state (a backup is never overwritten or
  deleted: the refusal names the archive step above).

``--dry-run`` is a full rehearsal that writes nothing. It runs every guard above, computes
the matrix the re-run WOULD record, applies the matrix checks below to it, and exits 1 on
any mismatch.

A real run backs up the state file (exclusive create, sha256 verified), prints the
ABSOLUTE restore command (flushed, to stdout and stderr) BEFORE the first mutation, then
runs ``tournament_round.py --scores-only`` at --as-of: no registration, no research-queue
drain, no prune, no promotion, and nothing archived. Then it verifies:
- the weekly round's unit did not run meanwhile: re-read after the child exits, it is
  still idle and its ExecMainStartTimestamp is the one the guard read. The weekly writer
  takes no lock, so this is the check; the re-score is run Sun 2026-10-11 17:00–20:00Z,
  far from the weekly timer (Mon ~06:52Z);
- the matrix: its digests are the registered family's (``--expect-digests`` of them), its
  max-stat crit is within ``--crit-tol`` of ``--expect-crit``, and it equals the PERSISTED
  round exactly (the same events, and every b_base, cell count and θ row) except the
  APPROVED change, which must equal its reviewed values (``APPROVED_CHANGES``). Under
  the rule: every θ row and cell count exactly the persisted ones, and every event's
  b_base exactly the persisted IDENTITY row there;
- every θ of the matrix: its LAST record at --as-of is scored and G2 judges it by
  maxstat (``round_lower_bound``), never the Bonferroni fallback;
- the baseline has a scored record at --as-of;
- the run skipped nothing for a scorer or record failure.
ANY failure after the backup, an exception or an interrupt included, prints the restore
command again and exits non-zero. A backup that cannot be written or verified is never
offered as a restore: the run stops with the state untouched.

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
import math
import os
import struct
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

REPO = Path(__file__).resolve().parents[1]
UNIT = "sibyl-tournament-round@weather.service"
#: The run's skip reasons that mean a θ was not re-scored (``tournament_round.py``).
FAIL_SKIPS = ("scorer_failed", "record_failed")
#: NY 09-30's approved θ Briers in round 1 (digest -> Brier), for ``APPROVED_CHANGES``.
_ROUND1_NY_B_CH = {
    "1cdc8ba5c14a5df0945b59498327d00d721236657cfb8fa05940627221f9ce80": 0.1080448813269979,
    "1e314a4d55f0726b7dfa3bdc2846bc86f4a673256136a8a70221a700643f29ce": 0.14998367442418672,
    "459dd56fdedc8010e50a2261f0df6022d66241a817b5bdfa67dd6458e65c8e6c": 0.19095843449098251,
    "506eda588ff6f6c41a844d53f6a4d8079207d189c4d37c9921d342518a75b57b": 0.15258117326705065,
    "58e1b99e8a0788c5c15e52b2d8ef542871b22a4865b4958ba02f84e608778463": 0.23847406110243774,
    "727b7317c2dbc5c47caff1c6b529550628afc6351b6f3f4d33981707cf44d330": 0.2834963731811771,
    "74a3c473293a10f1ee7fdf379936e656c442fadf8b8cca76ec5516a322ef2cd6": 0.19062791105889657,
    "9027e61fbd8b5edeceafa0d50c9ab88c4539d74306facbce41ebd257a6a605fa": 0.17140245109028507,
    "91d1e917dc447219667d54688b364e3c8989490f7e3fe2449ee521403fb1c137": 0.2518177948330577,
    "9890e3719f6165c7a5861f195b246667becdfd39218ba1483bbfdf244e4967dc": 0.2240589544876234,
    "bbe9afa5f0dc8b2ca90fac1a6a179fb38d63c2fa1079c42b613ed298d3dd2ca2": 0.10602370008454086,
    "e25364df4aa4a84e19af9b59a32312c53eb1b80c56805c163243bf3d661b98d6": 0.11352875423986335,
}
#: The ONE change the ADR-026 amendment (2026-10-07) approved, per round re-scored: round
#: 1's NY 09-30 gains its missing leg's rest cell (5 -> 6 cells). The values are the
#: reviewed result, built from round 1's real rows (tests/fixtures/weather_g2/) and
#: reproduced on gmk by the dry-run rehearsal. Every other event must re-score
#: bit-identically. A bare "one more cell" exemption passed any values (G2b review round 2).
APPROVED_TOL = 1e-12
APPROVED_CHANGES: dict[str, dict[str, dict[str, Any]]] = {
    "2026-10-05T06:44:27.793532+00:00": {
        "WX:DAILY_HIGH:2026-09-30:NY": {
            "b_base": 0.2835200139236699,
            "n_cells": 6,
            "b_ch": _ROUND1_NY_B_CH,
        },
    },
}
#: The rule-pinned approved change of the 2026-10-08 amendment (#2498, D1 = R): every θ
#: row and cell count unchanged, and each event's b_base := the persisted identity row.
RULE_IDENTITY_BASELINE = "identity-baseline"
#: A fixed event on which the clip binds (its first cell is below EPS): the identity-scored
#: incumbent differs there from the raw one, so the probe can tell the two scorers apart.
_PROBE_EVENT = ((0.00002, 0.01, False), (0.7, 0.69, True), (0.29998, 0.30, False))
#: The unit is idle only in these states (a oneshot at rest is inactive/dead).
IDLE_ACTIVE = ("inactive", "failed")
IDLE_SUB = ("dead", "failed")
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


def guard_later_rounds(tournament: Any, key: str, through: str | None = None) -> None:
    """Refuse when any matrix or round record is newer than ``through``, the newest round
    this re-score session covers (default: the round re-scored itself)."""
    from sibyl.research.tournament import _utc_round_at

    through = through or key
    stamps = [
        *tournament.state.family_matrices,
        *(r.get("round_at") for r in tournament.state.rounds),
    ]
    later = sorted({at for s in stamps if (at := _utc_round_at(s)) is not None and at > through})
    if later and through == key:
        raise Refused(f"a later round already ran ({later[-1]}): {key} is not re-scored now")
    if later:
        raise Refused(f"a round after --through {through} already ran ({later[-1]})")
    session = "" if through == key else f" (--through; re-scoring {key})"
    guard_ok("later rounds", f"none after {through}{session}; {len(stamps)} round stamps examined")


class UnitState(NamedTuple):
    """The weekly round unit as THIS user's manager reports it ("" when unreadable)."""

    load: str
    active: str
    sub: str
    #: ExecMainStartTimestamp, and its monotonic microseconds: a start moves both.
    started: str
    started_us: str

    def describe(self) -> str:
        return (
            f"{UNIT} LoadState={self.load or '?'} ActiveState={self.active or '?'} "
            f"SubState={self.sub or '?'} ExecMainStartTimestamp={self.started or '?'}"
        )

    def idle(self) -> bool:
        return self.load == "loaded" and self.active in IDLE_ACTIVE and self.sub in IDLE_SUB


_UNIT_PROPS = ("LoadState", "ActiveState", "SubState", "ExecMainStartTimestamp")


def read_unit_state(unit: str = UNIT) -> UnitState:
    """The weekly round unit's state in THIS user's manager."""
    cmd = ["systemctl", "--user", "show", unit]
    for prop in (*_UNIT_PROPS, "ExecMainStartTimestampMonotonic"):
        cmd += ["-p", prop]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return UnitState("", "", "", "", "")
    props = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    return UnitState(
        props.get("LoadState", ""),
        props.get("ActiveState", ""),
        props.get("SubState", ""),
        props.get("ExecMainStartTimestamp", ""),
        props.get("ExecMainStartTimestampMonotonic", ""),
    )


def guard_unit(read_state: Callable[[], UnitState]) -> UnitState:
    """Refuse unless the unit is LOADED in this manager and idle. A unit the manager
    cannot see reads ``ActiveState=inactive`` too (``LoadState=not-found``, measured on gmk
    2026-10-07), so inactive alone proves nothing. Returns what it read, for the re-read
    after the run."""
    state = UnitState(*read_state())
    if state.load != "loaded":
        raise Refused(
            f"the weekly round unit is not visible to this user's manager ({state.describe()}): "
            "run this as the user whose systemd --user runs the weekly round"
        )
    if not state.idle():
        raise Refused(f"the weekly round unit is not idle ({state.describe()})")
    guard_ok("unit", state.describe())
    return state


def unit_ran(before: UnitState, read_state: Callable[[], UnitState]) -> str | None:
    """Why the weekly round may have written while the re-score ran, or None. The weekly
    writer takes no lock, so the unit is re-read after the child exits: it must still be
    idle, and its last start the one the guard read."""
    after = UnitState(*read_state())
    if not after.idle():
        return f"the weekly round unit is not idle after the run ({after.describe()})"
    if (after.started, after.started_us) != (before.started, before.started_us):
        return (
            "the weekly round unit started during the re-score (ExecMainStartTimestamp "
            f"{before.started or '?'} -> {after.started or '?'}): the state may hold both "
            "writers' saves, and a restore also drops the weekly round's"
        )
    print(f"[rescore] unit after the run: ok ({after.describe()}; not started since the guard)")
    return None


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


def approved_change(key: str) -> dict[str, dict[str, Any]]:
    """The change the amendment approved for the round at ``key``, or Refused."""
    approved = APPROVED_CHANGES.get(key)
    if approved is None:
        raise Refused(f"no approved change for {key} (approved: {sorted(APPROVED_CHANGES)})")
    seen = ", ".join(f"{e}: {v['n_cells']} cells, {len(v['b_ch'])} θ" for e, v in approved.items())
    guard_ok("approved change", seen)
    return approved


def identity_digest() -> str:
    """The family's identity θ (1, 0), by its digest."""
    from sibyl.research import weather_predictor as wp

    return str(wp.predictor_digest(wp.canonical_predictor(1.0, 0.0)))


def _finite(x: Any) -> bool:
    return isinstance(x, int | float) and not isinstance(x, bool) and math.isfinite(x)


def _bits(x: float) -> bytes:
    """A float's bit pattern: equality here tells 0.0 from -0.0 (``==`` does not)."""
    return struct.pack("<d", float(x))


def _probe() -> tuple[bool, Any, float, float]:
    """Whether the running scorer has an incumbent helper, what it returns on a fixed event
    where the clip binds (``_PROBE_EVENT``), and the identity θ's and the raw incumbent's
    Brier there. Pre-#2498 code has no ``_incumbent_brier``: that code scores the raw
    incumbent. A helper that is present is called, whatever it returns."""
    from sibyl.research import weather_fitness as wf
    from sibyl.research import weather_predictor as wp

    at = datetime(2026, 10, 1, tzinfo=UTC)
    rows = [
        wf.FitnessRow(f"probe-{i}", "WX:DAILY_HIGH:2026-10-01:PROBE", at, p, m, label)
        for i, (p, m, label) in enumerate(_PROBE_EVENT)
    ]
    cells = [wp.Cell(r.p_yes, r.mid_yes, r.is_rest) for r in rows]
    q = wp.predict_event(wp.canonical_predictor(1.0, 0.0), cells)
    want = wf._brier([(x, r.label) for x, r in zip(q, rows, strict=True)])
    raw = wf._brier([(r.p_yes, r.label) for r in rows])
    if not hasattr(wf, "_incumbent_brier"):
        return False, None, want, raw
    helper = wf._incumbent_brier
    return True, (helper(rows) if callable(helper) else helper), want, raw


def probe_identity_scorer() -> None:
    """Refuse the rule on a scorer that does not score the incumbent through the identity
    θ: on a fixed event where the clip binds, the scorer must have the helper, and it must
    return a finite float bitwise equal to the identity's Brier (and not the raw one)."""
    present, got, want, raw = _probe()
    if not present:
        raise Refused("the running scorer has no identity-scored incumbent (pre-#2498 code)")
    if not _finite(got) or _bits(got) != _bits(want) or _bits(got) == _bits(raw):
        raise Refused(
            "the running scorer does not score the incumbent through the identity θ "
            f"(probe: {got!r}; identity {want!r}; raw {raw!r})"
        )
    guard_ok("scorer", "scores the incumbent through the identity θ (#2498)")


def probe_raw_scorer() -> None:
    """The default mode's inverse (#2498 review P2): ``APPROVED_CHANGES`` pins round 1's
    G2a change, which a scorer that scores the incumbent through the identity can never
    reproduce. Its matrix check would only fail AFTER the backup and the child, so the
    scorer is checked here, before any write: pre-#2498 code (no helper) passes; a helper
    that is present must return a finite float bitwise equal to the raw incumbent's."""
    present, got, want, raw = _probe()
    if present and (not _finite(got) or _bits(got) != _bits(raw) or _bits(got) == _bits(want)):
        raise Refused(
            "the running scorer scores the incumbent through the identity θ (#2498), or not "
            "as the raw incumbent, but APPROVED_CHANGES pins the raw-incumbent (G2a) change: "
            f"re-score under --rule {RULE_IDENTITY_BASELINE} (probe: {got!r}; identity "
            f"{want!r}; raw {raw!r})"
        )
    guard_ok("scorer", "scores the raw incumbent (G2a)")


def _rule_problem(matrix: Any, identity: str) -> str | None:
    """Why a persisted round is NOT under the rule yet, or None: it must have a matrix
    that parses, holding the identity's row, and every event's b_base must be finite and
    bitwise equal to the identity row there."""
    from sibyl.research import weather_paired_gate as pg

    if not isinstance(matrix, dict) or pg.parse_matrix(matrix) is None:
        return "no valid matrix"
    row = (matrix.get("b_ch") or {}).get(identity)
    if row is None:
        return "no identity row"
    events = matrix["events"]
    if len(row) != len(events):
        return "the identity row does not cover the events"
    for e, b in zip(events, row, strict=True):
        if not (_finite(e[1]) and _finite(b)) or _bits(e[1]) != _bits(b):
            return f"b_base is not the identity row at {e[0]}"
    return None


def approved_rule(tournament: Any, key: str) -> str:
    """The rule-pinned approved change (``RULE_IDENTITY_BASELINE``), or Refused: the
    running scorer must implement it, the persisted matrix must hold the identity's row
    to pin to, and every OLDER round, read from the records AND the matrices, must be
    under the rule already (oldest first). The approval is printed last, once all hold."""
    from sibyl.research.tournament import _utc_round_at

    probe_identity_scorer()
    identity = identity_digest()
    if identity not in tournament.state.family_matrices[key]["b_ch"]:
        raise Refused(f"the persisted matrix at {key} has no identity row ({identity[:12]})")
    matrices = {
        at: m for raw, m in tournament.state.family_matrices.items()
        if (at := _utc_round_at(raw)) is not None
    }  # fmt: skip
    stamps = [
        *tournament.state.family_matrices,
        *(r.get("round_at") for r in tournament.state.rounds),
    ]
    older = sorted({at for s in stamps if (at := _utc_round_at(s)) is not None and at < key})
    for at in older:
        if (why := _rule_problem(matrices.get(at), identity)) is not None:
            raise Refused(f"re-score oldest first: {at} is not under the rule yet ({why})")
    guard_ok(
        "oldest first",
        f"{len(older)} older round(s), all under the rule" if older else "no older round",
    )
    guard_ok(
        "approved change",
        f"rule {RULE_IDENTITY_BASELINE}: b_base := the persisted identity row; every θ row "
        "and cell count unchanged",
    )
    return RULE_IDENTITY_BASELINE


def pin_to_rule(new: dict[str, Any], persisted: dict[str, Any]) -> tuple[list[str], list[str]]:
    """How the re-scored matrix departs from the RULE (#2498), and the events whose
    b_base changed: the same events and digests, every θ row and cell count EXACTLY the
    persisted ones, and every event's b_base EXACTLY the persisted identity row there.
    Read from the persisted matrix alone: nothing is recomputed, so it is not circular."""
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
    identity = identity_digest()
    ident = persisted["b_ch"].get(identity)
    if ident is None:
        return [f"the persisted matrix has no identity row ({identity[:12]})"], []
    failed, changed = [], []
    for key, i in sorted(old_events.items()):
        j = new_events[key]
        _k, b_old, n_old = persisted["events"][i]
        _k, b_new, n_new = new["events"][j]
        moved = sorted(
            d[:12]
            for d in persisted["b_ch"]
            if not _finite(new["b_ch"][d][j])
            or _bits(new["b_ch"][d][j]) != _bits(persisted["b_ch"][d][i])
        )
        off = []
        if n_new != n_old:
            off.append(f"cells {n_old} -> {n_new}")
        if moved:
            off.append(f"θ moved: {', '.join(moved)}")
        if not _finite(b_new) or _bits(b_new) != _bits(ident[i]):
            off.append(f"b_base {b_new!r}, the persisted identity row {ident[i]!r}")
        if off:
            failed.append(f"{key}: not the rule's change ({'; '.join(off)})")
        if not _finite(b_new) or _bits(b_new) != _bits(b_old):
            changed.append(key)
    return failed, changed


def archive_step(backup: Path) -> str:
    """The documented step that moves a finished re-score's backup out of the checkout,
    verified and never deleted. The next re-score refuses while a backup sits beside the
    state, so a session archives each backup before its next step."""
    dest = Path.home() / "rescore-backups"
    return (
        f"install -d -m 700 {dest} && mv -n {backup} {dest}/ && sha256sum "
        f"{dest}/{backup.name} (it must equal the sha256 the run printed)"
    )


def _close(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=0.0, abs_tol=APPROVED_TOL)


def pin_to_persisted(
    new: dict[str, Any], persisted: dict[str, Any], approved: dict[str, dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """How the re-scored matrix departs from the persisted round plus the approved change,
    and the events that changed. The event set and the digest set must be the persisted
    ones. Every event outside ``approved`` must be EXACTLY the persisted one (b_base, cell
    count, every θ's Brier); every approved event must equal its approved values (the cell
    count exactly, the Briers within ``APPROVED_TOL``); and the changed events must be the
    approved ones."""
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
    if absent := sorted(set(approved) - set(old_events)):
        return [f"the approved event(s) {absent} are not in the round"], []
    failed, changed = [], []
    for key, i in sorted(old_events.items()):
        j = new_events[key]
        _k, b_old, n_old = persisted["events"][i]
        _k, b_new, n_new = new["events"][j]
        row = {d: new["b_ch"][d][j] for d in new["b_ch"]}
        moved = sorted(d[:12] for d in row if row[d] != persisted["b_ch"][d][i])
        if (b_new, n_new) != (b_old, n_old) or moved:
            changed.append(key)
        want = approved.get(key)
        if want is None:
            if key in changed:
                failed.append(
                    f"{key}: changed, and not an approved change (b_base {b_old} -> {b_new}, "
                    f"cells {n_old} -> {n_new}, θ moved: {', '.join(moved) or 'none'})"
                )
            continue
        off = []
        if n_new != want["n_cells"]:
            off.append(f"cells {n_new}, approved {want['n_cells']}")
        if not _close(b_new, want["b_base"]):
            off.append(f"b_base {b_new!r}, approved {want['b_base']!r}")
        if set(want["b_ch"]) != set(row):
            off.append("its θ are not the approved ones")
        elif wrong := sorted(d[:12] for d in row if not _close(row[d], want["b_ch"][d])):
            off.append(f"θ off the approved values: {', '.join(wrong)}")
        if off:
            failed.append(f"{key}: not the approved change ({'; '.join(off)})")
    if not failed and sorted(changed) != sorted(approved):
        failed.append(f"the changed events {changed} are not the approved {sorted(approved)}")
    return failed, changed


def matrix_checks(
    matrix: dict[str, Any],
    key: str,
    digests: frozenset[str],
    persisted: dict[str, Any],
    approved: dict[str, dict[str, Any]] | str,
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
    if isinstance(approved, str):
        pinned, changed = pin_to_rule(matrix, persisted)
    else:
        pinned, changed = pin_to_persisted(matrix, persisted, approved)
    failed += pinned
    moved = ", ".join(changed) or "none"
    print(f"[rescore] the approved change moved {len(changed)} event(s): {moved}")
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
    unit_state: Callable[[], UnitState] = read_unit_state,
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
    p.add_argument(
        "--rule",
        choices=[RULE_IDENTITY_BASELINE],
        help="Pin the re-score by a RULE read from the persisted matrix (ADR-026 amendment "
        "2026-10-08, #2498) instead of APPROVED_CHANGES' constants.",
    )
    p.add_argument(
        "--through",
        help="The newest round this re-score session covers (default: --as-of). A round "
        "newer than it refuses; under --rule, rounds are re-scored oldest first.",
    )
    args = p.parse_args(argv)

    from sibyl.research.tournament import _utc_round_at

    key = _utc_round_at(args.as_of)
    if key is None:
        print(f"REFUSED: --as-of {args.as_of!r} is not an ISO-8601 instant", file=sys.stderr)
        return 2
    if args.through is not None and not args.rule:
        print(
            f"REFUSED: --through needs --rule {RULE_IDENTITY_BASELINE} (the constants' "
            "re-score covers one round)",
            file=sys.stderr,
        )
        return 2
    args.through_key = key if args.through is None else _utc_round_at(args.through)
    if args.through_key is None or args.through_key < key:
        print(
            f"REFUSED: --through {args.through!r} is not an ISO-8601 instant at or after "
            f"--as-of {key}",
            file=sys.stderr,
        )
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
    unit_state: Callable[[], UnitState],
    now: Callable[[], datetime],
    db: Any,
) -> int:
    from sibyl.research.tournament import _utc_round_at

    # Read under the lock: the state the tournament loaded at construction may predate it.
    tournament.state = type(tournament.state).load(state_path)
    recorded = sorted(tournament.state.family_matrices)
    if key not in recorded:
        raise Refused(f"no recorded round at {key} in {state_path} (recorded: {recorded})")
    guard_ok("round", f"a matrix recorded at {key}")
    if args.through is not None:
        stamps = {
            at
            for s in (
                *tournament.state.family_matrices,
                *(r.get("round_at") for r in tournament.state.rounds),
            )
            if (at := _utc_round_at(s)) is not None
        }
        if args.through_key not in stamps:
            raise Refused(f"--through {args.through_key} is not a recorded round_at")
    guard_later_rounds(tournament, key, args.through_key)
    unit_before = guard_unit(unit_state)
    if args.rule:
        approved: dict[str, dict[str, Any]] | str = approved_rule(tournament, key)
    else:
        probe_raw_scorer()
        approved = approved_change(key)
    k, digests = family_evidence(tournament, args.expect_digests)
    if (refusal := baseline_refused(tournament)) is not None:
        raise Refused(f"the round would refuse: {refusal}")
    guard_ok("baseline_refusal", "None")
    pattern = f"{state_path.stem}.pre-rescore-*"
    if existing := sorted(state_path.parent.glob(pattern)):
        raise Refused(
            f"a pre-rescore backup already exists: {existing[0]}. A backup is never "
            f"overwritten or deleted: archive it first, verified: {archive_step(existing[0])}"
        )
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
        failed, crit = matrix_checks(m, key, digests, persisted, approved, args)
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
    # The state is untouched until the round runs: a backup that cannot be written or
    # verified stops the run here, and is never offered as a restore.
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(state_path.read_bytes())
        digest = _sha256(backup)
        verified = digest == _sha256(state_path)
    except Exception as exc:  # noqa: BLE001 — a backup we cannot vouch for stops the run
        print(
            f"FAILED: the backup {backup} could not be written ({type(exc).__name__}: {exc}). "
            "The state is untouched; remove the partial backup before a retry.",
            file=sys.stderr,
        )
        return 1
    if not verified:
        print(
            f"FAILED: the backup {backup} does not match the state file. The state is "
            "untouched; remove the backup before a retry.",
            file=sys.stderr,
        )
        return 1
    print(f"[rescore] backed up to {backup} (sha256 {digest[:16]})", flush=True)
    for stream in (sys.stdout, sys.stderr):
        print(f"[rescore] to restore: {restore}", file=stream, flush=True)

    try:
        rc, stdout = (runner or _run)(cmd)
        if (ran := unit_ran(unit_before, unit_state)) is not None:
            print(f"FAILED: {ran}. Restore: {restore}", file=sys.stderr)
            return 1
        if rc != 0:
            print(f"FAILED: the round exited {rc}. Restore: {restore}", file=sys.stderr)
            return 1
        tournament.state = type(tournament.state).load(state_path)
        matrix = tournament.state.family_matrices.get(key)
        if matrix is None:
            print(f"FAILED: no matrix at {key} after the run. Restore: {restore}", file=sys.stderr)
            return 1
        failed, crit = matrix_checks(matrix, key, digests, persisted, approved, args)
        failed += record_checks(tournament, key, k, digests)
        failed += skipped_failures(stdout)
        print(f"[rescore] {key}: re-scored matrix {len(matrix['b_ch'])} θ, crit {crit:.4f}")
        if failed:
            print(f"FAILED: {'; '.join(failed)}. Restore: {restore}", file=sys.stderr)
            return 1
        print("[rescore] OK: every θ's last record agrees with the matrix (maxstat)")
        print(PG_NOT_REWRITTEN, flush=True)
    except BaseException as exc:  # noqa: BLE001 — every failure after the backup names the restore
        print(
            f"FAILED: {type(exc).__name__}: {exc}. Restore: {restore}", file=sys.stderr, flush=True
        )
        return 130 if isinstance(exc, KeyboardInterrupt) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
