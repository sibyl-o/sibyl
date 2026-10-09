"""The RSI page's route: weather v3 G2 rounds, θ streaks and the round clock (read-only).

``GET /api/portal/rsi/weather`` feeds ``pages/rsi.html``. Every gate number on it is the GATE'S
OWN judgement, never recomputed here:

- **Current state.** For each θ at each round, ``weather_paired_gate.paired_streak``'s ``judged``
  (a ``RoundBound``: crit, method, lb, passed) over the θ's records up to that round, built
  exactly as ``WeatherTournament._paired_verdict`` builds them. The newest round's value is the
  one ``_paired_verdict`` puts in its snapshot. A round's crit and live-θ count are read off those
  bounds: no bootstrap, max-stat or bound is computed in this module.
- **Archived at round time.** The persisted PG ``family_run`` rows' ``judged.*``, read in a READ
  ONLY transaction through ``scripts/check_v111_weather.py``'s own reader. PG is never rewritten
  by a re-score, so the two columns can differ, and the page shows both.
- **A Bonferroni fallback** (the round's matrix fails ``_matrix_problem``) shows
  ``method: bonferroni`` and NO crit, exactly as the gate records it.

The route only reads. It never saves the tournament state (a test pins the state's sha256
across a call), never registers, promotes or retires a θ, and opens PG read-only. Non-finite
gate values (a degenerate round's crit is +inf) become ``null`` plus a named reason, because a
raw ``inf`` cannot be rendered honestly. The gate work runs in a worker thread behind a
single-flight cache keyed by (state sha256, registry digests, newest ``family_run`` verdict id),
and the numbers are frozen while the weekly round service is running: the round writes the state
several times per run, so a mid-run read could mix rounds.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import logging
import math
import re
import subprocess
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from sibyl.monitoring.cache_helpers import SingleFlightTTL
from sibyl.monitoring.portal_routes import _safe_error

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[3]
#: The archive reader the v1.1.1 probe itself uses (M1-M3): loaded from the deployed checkout.
_PROBE_PATH = _REPO_ROOT / "scripts" / "check_v111_weather.py"
#: The weekly round's cadence: one round a week (``sibyl-tournament-round@weather.timer``).
ROUND_SPACING = timedelta(days=7)
CLOCK_TIMEOUT_S = 10.0
_ARCHIVE_TIMEOUT_MS = 10_000
STRADDLE_TIMER = "sibyl-weather-straddle.timer"
STRADDLE_SERVICE = "sibyl-weather-straddle.service"
#: The straddle unit's own exit legend (``SuccessExitStatus=0 42``).
_STRADDLE_EXIT = {0: "clean", 42: "detected and paged"}
_N_LIVE_RE = re.compile(r"max-stat over (\d+) of (\d+) θ")
_G6_NOTE = (
    "not recomputed off-round: the round reads R2 at round time (the archived verdict holds it)"
)

#: The gate composite, content-addressed: a new state, registry or archived run is a new key.
_GATE_CACHE = SingleFlightTTL(ttl_seconds=3600.0)
_LAST_GATE: dict[str, Any] | None = None
_LAST_GATE_LOCK = threading.Lock()
_PROBE_MODULE: ModuleType | None = None
_CODE_SHA: str | None = None


def _reset_rsi_cache() -> None:
    """Test helper — drop the RSI gate cache and the frozen last read."""
    global _LAST_GATE
    _GATE_CACHE.clear()
    with _LAST_GATE_LOCK:
        _LAST_GATE = None


# ---------------------------------------------------------------- seams (patched by tests)


def _clock_runner() -> Callable[[list[str], float], Any]:
    """The systemctl runner the round clock is read with (``doctor.probes.units``)."""
    from sibyl.doctor.probes.units import _default_runner

    return _default_runner


def _registry(project_root: Path) -> Any:
    """The model registry the gate's family count K is read from (PG on gmk)."""
    from sibyl.models.registry import ModelRegistry

    return ModelRegistry(path=project_root / "models" / "registry.json")


def _archive_db() -> Any:
    """The PG handle for the ``family_run`` archive, or None when PG is unreachable."""
    from sibyl.monitoring import portal_routes

    return portal_routes._try_pg()


# ---------------------------------------------------------------- small helpers


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _number(value: Any) -> tuple[float | None, str | None]:
    """A gate float as (value, None), or (None, reason) when it is missing or non-finite."""
    if value is None:
        return None, None
    v = float(value)
    if math.isfinite(v):
        return v, None
    return None, f"non-finite ({'+inf' if v > 0 else '-inf' if v < 0 else 'nan'})"


def _probe() -> ModuleType:
    """``scripts/check_v111_weather.py``, loaded once (it has no import-time side effects; its
    ``gather()`` writes ``PGOPTIONS`` and is never called here)."""
    global _PROBE_MODULE
    if _PROBE_MODULE is None:
        spec = importlib.util.spec_from_file_location("_rsi_check_v111_weather", _PROBE_PATH)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {_PROBE_PATH}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _PROBE_MODULE = module
    return _PROBE_MODULE


def _code_sha() -> str | None:
    """The dashboard checkout's HEAD (fixed for the process's lifetime: a deploy restarts it)."""
    global _CODE_SHA
    if _CODE_SHA is None:
        try:
            done = subprocess.run(
                ["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            _CODE_SHA = done.stdout.strip() if done.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            _CODE_SHA = ""
    return _CODE_SHA or None


def state_path(project_root: Path) -> Path:
    """The weather v3 state, anchored at the project root (never the cwd)."""
    from sibyl.research.tournament import WEATHER_VENUE_STATE_PATH

    return project_root / WEATHER_VENUE_STATE_PATH


def _state_identity(path: Path, project_root: Path) -> dict[str, Any]:
    rel = str(path.relative_to(project_root)) if path.is_relative_to(project_root) else str(path)
    if not path.is_file():
        return {"path": rel, "exists": False}
    raw = path.read_bytes()
    return {
        "path": rel,
        "exists": True,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "mtime": _iso(datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)),
    }


# ---------------------------------------------------------------- the projection


def earliest_flip(streak: int, required: int, next_round: datetime | None) -> dict[str, Any]:
    """The earliest round θ could complete its streak, IF it passes every round from
    ``next_round`` on. A projection from the gate's streak and the clock, never a gate output.

    A failed round resets the streak to 0, so after a round in which every θ fails, the earliest
    flip is two weekly rounds after the next one (``next_round + 2 weeks``).
    """
    if streak >= required:
        return {
            "at": None,
            "status": "streak_complete",
            "rounds_needed": 0,
            "detail": "the streak is complete: G4-G6 decide at the next round",
        }
    if next_round is None:
        return {
            "at": None,
            "status": "unknown",
            "rounds_needed": required - streak,
            "detail": "the next round's time is unknown",
        }
    needed = required - streak
    at = next_round + ROUND_SPACING * (needed - 1)
    return {
        "at": _iso(at),
        "status": "projection",
        "rounds_needed": needed,
        "detail": f"{needed} more passing round(s), from the round at {_iso(next_round)}",
    }


# ---------------------------------------------------------------- the round clock (§4)


def read_clock(runner: Callable[[list[str], float], Any], now: datetime) -> dict[str, Any]:
    """The weekly round's clock and service state, through the straddle probe's own readers."""
    from sibyl.doctor.probes import weather_straddle as ws

    clock = ws.read_round_clock(runner, CLOCK_TIMEOUT_S, now)
    service = ws.read_round_service_state(runner, CLOCK_TIMEOUT_S)
    next_round = clock.scheduled or clock.as_of_earliest
    return {
        "scheduled": _iso(clock.scheduled),
        "as_of_earliest": _iso(clock.as_of_earliest),
        "as_of_latest": _iso(clock.as_of_latest),
        "previous_start": _iso(clock.previous_start),
        "last_trigger": _iso(clock.last_trigger),
        "source": clock.source,
        "next_round": _iso(next_round),
        "next_round_source": "timer draw" if clock.scheduled else "calendar",
        "service_state": service,
        "running": service in ws._RUNNING_STATES,
        "straddle": _read_straddle(runner, ws),
    }


def _read_straddle(runner: Callable[[list[str], float], Any], ws: ModuleType) -> dict[str, Any]:
    """The #2436 straddle tripwire's timer and last exit, with the unit's own exit legend."""
    import json

    out: dict[str, Any] = {"timer": STRADDLE_TIMER}
    res = runner(
        ["systemctl", "--user", "list-timers", "--all", "-o", "json", STRADDLE_TIMER],
        CLOCK_TIMEOUT_S,
    )
    try:
        entries = json.loads(res.stdout) if res.returncode == 0 else []
    except ValueError:
        entries = []
    entry = next(
        (e for e in entries if isinstance(e, dict) and e.get("unit") == STRADDLE_TIMER), None
    )
    out["next"] = _iso(ws._instant_usec(entry.get("next"))) if entry else None
    out["last"] = _iso(ws._instant_usec(entry.get("last"))) if entry else None
    res = runner(
        ["systemctl", "--user", "show", "-p", "ExecMainStatus", "--value", STRADDLE_SERVICE],
        CLOCK_TIMEOUT_S,
    )
    raw = (res.stdout or "").strip() if res.returncode == 0 else ""
    status = int(raw) if raw.isdigit() else None
    out["last_exit"] = status
    out["last_exit_meaning"] = (
        "unread" if status is None else _STRADDLE_EXIT.get(status, f"broken (exit {status})")
    )
    return out


# ---------------------------------------------------------------- the PG archive (read-only)


def read_archive(db: Any) -> dict[str, Any]:
    """The weekly ``family_run`` rows by round, newest verdict per ``as_of`` (READ ONLY).

    Returns ``{"by_round": {round_at: run}, "max_verdict_id", "unattributed",
    "newest_unreadable"}``; a run is ``{"verdict_id", "reason_code", "decided_at",
    "members": {digest: member}}`` or carries a ``problem``. Each row is judged as the probe
    judges it: ``_as_object``, the canonical-UTC ``as_of``, then a refusal (by reason_code OR a
    ``refused`` key, before any shape check: ``_refusal``), then ``_shape_problem``. A row
    whose round cannot be read is listed in ``unattributed``, never dropped; when it is the
    newest write, ``newest_unreadable`` says so (the probe's ``corrupt_row``).
    """
    from sibyl.research.tournament import _utc_round_at

    probe = _probe()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(f"SET LOCAL statement_timeout = {_ARCHIVE_TIMEOUT_MS}")
        cur.execute(probe._ROWS_SQL, (probe.PINNED_BAR_DIGEST,))
        # Newest verdict first, whatever order the driver returns (the SQL also orders so).
        rows = sorted(cur.fetchall(), key=lambda row: row[0], reverse=True)
    by_round: dict[str, dict[str, Any]] = {}
    unattributed: list[dict[str, Any]] = []
    max_id: int | None = None
    for verdict_id, reason_code, detail_type, raw, _bar, decided_at, _key in rows:
        max_id = verdict_id if max_id is None else max(max_id, verdict_id)
        detail, why = probe._as_object(detail_type, raw)
        round_at = None
        if detail is not None:
            as_of = detail.get("as_of")
            if probe._canonical_utc(as_of) is None:
                why = f"has as_of {as_of!r}, which is not the writer's canonical UTC form"
            else:
                round_at = _utc_round_at(str(as_of))
        if round_at is None:
            unattributed.append({"verdict_id": verdict_id, "why": why or "as_of unreadable"})
            continue
        if round_at in by_round:  # rows come newest verdict first
            continue
        run: dict[str, Any] = {
            "verdict_id": verdict_id,
            "reason_code": reason_code,
            "decided_at": None if decided_at is None else str(decided_at),
        }
        refused = probe._refusal({"reason_code": reason_code}, detail)
        problem = probe._shape_problem(detail)
        if refused is not None:
            run["problem"] = refused
        elif problem is not None:
            run["problem"] = problem
        else:
            run["members"] = {
                m.get("digest"): m
                for m in detail.get("family", [])
                if isinstance(m, dict) and m.get("digest")
            }
        by_round[round_at] = run
    attributed = [run["verdict_id"] for run in by_round.values()]
    newest_bad = max((u["verdict_id"] for u in unattributed), default=None)
    return {
        "by_round": by_round,
        "max_verdict_id": max_id,
        "unattributed": unattributed,
        "newest_unreadable": newest_bad is not None
        and (not attributed or newest_bad > max(attributed)),
    }


def _archived_member(run: dict[str, Any] | None, digest: str, round_at: str) -> dict[str, Any]:
    from sibyl.research.tournament import _utc_round_at

    if run is None:
        return {"state": "no_archive"}
    if "problem" in run:
        return {"state": "unreadable", "detail": run["problem"]}
    member = run["members"].get(digest)
    if member is None:
        return {"state": "not_in_run"}
    judged = member.get("judged")
    if not isinstance(judged, dict) or _utc_round_at(str(judged.get("round_at"))) != round_at:
        return {"state": "not_judged", "decision": member.get("decision")}
    return {
        "state": "judged",
        "method": judged.get("method"),
        "crit": judged.get("crit"),
        "lb": judged.get("lb"),
        "passed": judged.get("passed"),
        "code": judged.get("code"),
        "mean": judged.get("mean"),
    }


# ---------------------------------------------------------------- the gate composite (§1, §2)


class StateMissing(RuntimeError):
    pass


def _bound_view(bound: Any, delta: float) -> dict[str, Any]:
    """One θ's G2 at one round, as the gate judged it (values only renamed, never computed)."""
    crit, crit_why = _number(bound.crit)
    lb, lb_why = _number(bound.lb)
    mean, _ = _number(bound.mean)
    return {
        "passed": bool(bound.passed),
        "code": bound.code,
        "method": bound.method,
        "n_events": bound.n_events,
        "coverage": [bound.n_digests, bound.k],
        "crit": crit,
        "crit_reason": crit_why,
        "lb": lb,
        "lb_reason": lb_why
        or (
            None
            if bound.lb is not None or bound.method == "none"
            else "no bound: the gate excluded this θ (zero se)"
        ),
        "lb_minus_delta": None if lb is None else lb - delta,
        "mean": mean,
        "detail": bound.detail,
    }


def _round_summary(views: list[dict[str, Any]], raw_crits: list[Any]) -> dict[str, Any]:
    """A round's crit, method and live-θ count, read off its θ's bounds (the gate's own)."""
    methods = sorted({v["method"] for v in views})
    out: dict[str, Any] = {"methods": methods}
    distinct = {repr(c) for c in raw_crits}
    if not raw_crits:
        why = (
            "the gate fell back to Bonferroni: no max-stat crit"
            if "bonferroni" in methods
            else "no θ was judged by the max-stat at this round"
        )
        out.update(crit=None, crit_reason=why)
    elif len(distinct) > 1:
        out.update(crit=None, crit_reason=f"θ disagree on the crit: {sorted(distinct)}")
    else:
        crit, crit_why = _number(raw_crits[0])
        out.update(crit=crit, crit_reason=crit_why)
    lives = {m.group(1) for v in views if (m := _N_LIVE_RE.search(v["detail"] or ""))}
    out["n_live"] = int(next(iter(lives))) if len(lives) == 1 else None
    out["method"] = methods[0] if len(methods) == 1 else "mixed"
    return out


def compute_gate(
    project_root: Path, registry: Any, archive: dict[str, Any] | None, archive_error: str | None
) -> dict[str, Any]:
    """§1 rounds and §2 θ, from the gate's own read path. Pure reads; runs in a worker thread."""
    from sibyl.research import tournament as T
    from sibyl.research import weather_paired_gate as pg
    from sibyl.research import weather_predictor as wp

    path = state_path(project_root)
    if not path.is_file():
        raise StateMissing(f"state file missing: {path.relative_to(project_root)}")
    t = T.WeatherTournament(state_path=path)
    t.trials_registry = registry
    bar = t.PROMOTION_BAR
    spec = T.paired_gate_spec(bar)
    if spec is None:
        raise RuntimeError(f"bar {bar.version} declares no paired gate")
    k, family = t._family_evidence()
    matrices = {(T._utc_round_at(at) or at): m for at, m in t.state.family_matrices.items()}
    thetas = [(n, s) for n, s in sorted(t.state.challengers.items()) if not t._is_baseline(n, s)]
    records = {n: t.rounds_for(n) for n, _ in thetas}
    round_ats = sorted(set(matrices) | {r.round_at for recs in records.values() for r in recs})
    by_round = (archive or {}).get("by_round", {})

    def theta_meta(name: str, s: dict[str, Any]) -> dict[str, Any]:
        theta = ((s.get("predictor") or {}).get("theta")) or {}
        a, b = theta.get("a"), theta.get("b")
        digest = s.get("predictor_digest")
        return {
            "name": name,
            "digest": digest,
            "digest12": (digest or "")[:12],
            "a": a,
            "b": b,
            "market_only": a == 0,
        }

    rounds: list[dict[str, Any]] = []
    for at in round_ats:
        raw = matrices.get(at)
        fm = pg._dated_matrix(pg.parse_matrix(raw)) if raw is not None else None
        keys = [e[0] for e in fm.events] if fm is not None else []
        run = by_round.get(at)
        per_theta, views, raw_crits = [], [], []
        for name, s in thetas:
            digest = s.get("predictor_digest")
            row = theta_meta(name, s)
            mine = [r for r in records[name] if r.round_at <= at]
            if not digest or not any(r.round_at == at for r in mine):
                row.update(
                    current={"state": "no_record"},
                    archived=_archived_member(run, digest or "", at),
                    archive_state="n/a",
                )
                per_theta.append(row)
                continue
            inputs = [
                pg.RoundInput(r.round_at, r.ic, r.paired, matrices.get(r.round_at)) for r in mine
            ]
            _counted, stop, why, judged = pg.paired_streak(
                inputs,
                digest=digest,
                k=k,
                spec=spec,
                family_tag=wp.FAMILY_TAG,
                streak_required=bar.streak_required,
                spaced=t._rounds_are_spaced,
                family_digests=family,
            )
            if judged is None or judged.round_at != at:
                row["current"] = {"state": "not_judged", "code": stop, "detail": why}
            else:
                view = _bound_view(judged.bound, spec.delta)
                views.append(view)
                if judged.bound.method == "maxstat" and judged.bound.crit is not None:
                    raw_crits.append(judged.bound.crit)
                row["current"] = {"state": "judged", **view}
            archived = _archived_member(run, digest, at)
            row["archived"] = archived
            row["archive_state"] = _compare(row["current"], archived)
            per_theta.append(row)
        summary = _round_summary(views, raw_crits)
        lbs = [v["lb_minus_delta"] for v in views if v["lb_minus_delta"] is not None]
        rounds.append(
            {
                "round_at": at,
                "has_matrix": raw is not None,
                "matrix_parses": fm is not None,
                "n_events": len(keys) if fm is not None else None,
                "event_set_sha256": pg.event_set_sha256(keys)[:16] if keys else None,
                "k": k,
                "n_judged": len(views),
                "n_pass": sum(v["passed"] for v in views),
                "best_lb_minus_delta": max(lbs) if lbs else None,
                **summary,
                "archived": _run_view(run, archive_error),
                "differs_from_state": any(
                    r["archive_state"] in ("differs", "not_judged") for r in per_theta
                ),
                "thetas": per_theta,
            }
        )

    theta_now: list[dict[str, Any]] = []
    statuses = _registry_statuses(registry, wp)
    for name, s in thetas:
        row = theta_meta(name, s)
        row.update(
            active=s.get("active", True),
            deactivated_at=s.get("deactivated_at"),
            registered_at=s.get("registered_at"),
            registry_status=statuses.get(row["digest"]) if statuses is not None else None,
        )
        v = t._paired_verdict(name, spec)
        judged = v.snapshot.get("judged") if isinstance(v.snapshot, dict) else None
        _kept, floor_code, floor_detail = pg.evidence_floor(v.streak, spec)
        row.update(
            code=v.code,
            detail=v.detail,
            streak=len(v.streak),
            streak_required=bar.streak_required,
            streak_rounds=[sr.round_at for sr in v.streak],
            judged=_snapshot_view(judged, spec.delta),
            g4={"code": floor_code, "detail": floor_detail},
            g6=_G6_NOTE,
        )
        theta_now.append(row)

    return {
        "rounds": rounds,
        "thetas": theta_now,
        "k": k,
        "n_family_digests": None if family is None else len(family),
        "bar": {
            "version": bar.version,
            "digest": bar.digest(),
            "edge_claim": bar.edge_claim,
            "streak_required": bar.streak_required,
        },
        "spec": {
            "version": spec.version,
            "digest": spec.digest(),
            "delta": spec.delta,
            "min_events": spec.min_events,
            "min_dates": spec.min_dates,
        },
    }


def _snapshot_view(judged: dict[str, Any] | None, delta: float) -> dict[str, Any] | None:
    if not isinstance(judged, dict):
        return None
    lb, lb_why = _number(judged.get("lb"))
    crit, crit_why = _number(judged.get("crit"))
    return {
        "round_at": judged.get("round_at"),
        "method": judged.get("method"),
        "passed": judged.get("passed"),
        "code": judged.get("code"),
        "lb": lb,
        "lb_reason": lb_why,
        "lb_minus_delta": None if lb is None else lb - delta,
        "crit": crit,
        "crit_reason": crit_why,
        "coverage": judged.get("coverage"),
        "n_events": judged.get("n_events"),
    }


def _registry_statuses(registry: Any, wp: ModuleType) -> dict[str, str | None] | None:
    try:
        rows = wp._family_rows(registry)
    except Exception:  # noqa: BLE001 — the gate reports K unreadable on its own path
        logger.warning("rsi: registry family rows unreadable", exc_info=True)
        return None
    statuses: dict[str, str | None] = {}
    for e in rows.values():
        digest = (e.metrics or {}).get("config_hash")
        if digest:
            statuses[str(digest)] = getattr(e, "status", None)
    return statuses


def _same(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return float(a) == float(b)


def _compare(current: dict[str, Any], archived: dict[str, Any]) -> str:
    """How the archived judgement compares with the current one (same / differs / not_judged)."""
    if archived.get("state") != "judged":
        return (
            "not_judged" if archived.get("state") == "not_judged" else archived.get("state", "n/a")
        )
    if current.get("state") != "judged":
        return "differs"
    same = (
        current["passed"] == archived["passed"]
        and current["method"] == archived["method"]
        and _same(current["lb"], archived["lb"])
        and _same(current["crit"], archived["crit"])
    )
    return "same" if same else "differs"


def _run_view(run: dict[str, Any] | None, error: str | None) -> dict[str, Any]:
    if error is not None:
        return {"state": "error", "error": error}
    if run is None:
        return {"state": "no_archive"}
    out = {k: run[k] for k in ("verdict_id", "reason_code", "decided_at") if k in run}
    out["state"] = "unreadable" if "problem" in run else "archived"
    if "problem" in run:
        out["problem"] = run["problem"]
    return out


# ---------------------------------------------------------------- the composite


def _read_inputs(project_root: Path) -> dict[str, Any]:
    """The cheap reads the cache key is built from: state identity, registry, archive."""
    path = state_path(project_root)
    try:
        ident = _state_identity(path, project_root)
    except OSError as exc:
        ident = {"path": str(path), "error": _safe_error(exc)}
    from sibyl.research import weather_predictor as wp

    digests: list[str] = []
    registry, registry_error = None, None
    try:
        registry = _registry(project_root)
        digests = sorted(
            d
            for e in wp._family_rows(registry).values()
            if (d := (e.metrics or {}).get("config_hash"))
        )
    except Exception as exc:  # noqa: BLE001 — shown in provenance; the gate reports K unreadable
        registry_error = _safe_error(exc)
    archive, archive_error = None, None
    try:
        db = _archive_db()
        if db is None:
            archive_error = "PG unreachable: the archived column is not shown"
        else:
            archive = read_archive(db)
    except Exception as exc:  # noqa: BLE001 — the current column still renders
        archive_error = _safe_error(exc)
    key = "|".join(
        [
            ident.get("sha256", "missing"),
            hashlib.sha256("\n".join(digests).encode()).hexdigest()[:16],
            str((archive or {}).get("max_verdict_id")),
            "pg" if archive is not None else "nopg",
        ]
    )
    return {
        "ident": ident,
        "registry": registry,
        "registry_error": registry_error,
        "n_registry_digests": len(digests),
        "archive": archive,
        "archive_error": archive_error,
        "key": key,
    }


def _gate_sections(project_root: Path, inputs: dict[str, Any]) -> dict[str, Any]:
    """§1 and §2 as sections: each failure becomes ``{error}``, never an empty list."""
    computed_at = datetime.now(UTC).isoformat()
    try:
        gate = compute_gate(
            project_root, inputs["registry"], inputs["archive"], inputs["archive_error"]
        )
    except StateMissing as exc:
        err = {"error": str(exc)}
        return {"rounds": err, "thetas": err, "gate": None, "computed_at": computed_at}
    except Exception as exc:  # noqa: BLE001 — never error-page the dashboard
        logger.exception("rsi: gate read failed")
        err = {"error": _safe_error(exc)}
        return {"rounds": err, "thetas": err, "gate": None, "computed_at": computed_at}
    return {
        "rounds": gate.pop("rounds"),
        "thetas": gate.pop("thetas"),
        "gate": gate,
        "computed_at": computed_at,
    }


async def build_rsi_weather(project_root: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """The ``/api/portal/rsi/weather`` composite (``{generated_at, provenance, clock, rounds,
    thetas, frozen}``); each section is its own ``{error}`` on failure."""
    global _LAST_GATE
    now = now or datetime.now(UTC)
    out: dict[str, Any] = {"generated_at": now.isoformat(), "frozen": False}
    try:
        clock = await asyncio.to_thread(read_clock, _clock_runner(), now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("rsi: clock read failed", exc_info=True)
        clock = {"error": _safe_error(exc)}
    out["clock"] = clock

    inputs = await asyncio.to_thread(_read_inputs, project_root)
    running = isinstance(clock, dict) and clock.get("running") is True
    with _LAST_GATE_LOCK:
        last = _LAST_GATE
    if running and last is not None:
        sections, out["frozen"] = last, True
    else:
        sections = await _GATE_CACHE.get_or_load(
            inputs["key"], lambda: asyncio.to_thread(_gate_sections, project_root, inputs)
        )
        with _LAST_GATE_LOCK:
            _LAST_GATE = sections

    gate = sections["gate"] or {}
    next_round = None
    if isinstance(clock, dict) and clock.get("next_round"):
        next_round = datetime.fromisoformat(clock["next_round"])
    thetas = sections["thetas"]
    if isinstance(thetas, list):
        thetas = [
            {
                **row,
                "earliest_flip": earliest_flip(row["streak"], row["streak_required"], next_round),
            }
            for row in thetas
        ]
    out["rounds"] = sections["rounds"]
    out["thetas"] = thetas
    out["provenance"] = {
        "state": inputs["ident"],
        "bar": {
            **gate.get("bar", {}),
            "pinned_digest": _pinned_bar_digest(),
            "pinned": gate.get("bar", {}).get("digest") == _pinned_bar_digest() if gate else None,
        },
        "spec": gate.get("spec"),
        "k": gate.get("k"),
        "n_family_digests": gate.get("n_family_digests"),
        "n_registry_digests": inputs["n_registry_digests"],
        "registry_error": inputs["registry_error"],
        "archive_error": inputs["archive_error"],
        "archive_unattributed": (inputs["archive"] or {}).get("unattributed"),
        "archive_newest_unreadable": (inputs["archive"] or {}).get("newest_unreadable"),
        "code_sha": _code_sha(),
        "cache_key": inputs["key"],
        "computed_at": sections["computed_at"],
    }
    return out


def _pinned_bar_digest() -> str | None:
    try:
        return str(_probe().PINNED_BAR_DIGEST)
    except Exception:  # noqa: BLE001 — shown as unknown, never guessed
        logger.warning("rsi: probe module unreadable", exc_info=True)
        return None


def register_rsi_routes(router: Any, *, Role: Any, require_role: Any, project_root: Path) -> None:
    """Attach ``GET /api/portal/rsi/weather`` (ANALYST, read-only) to the portal router."""

    @router.get("/api/portal/rsi/weather")
    async def api_portal_rsi_weather(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        try:
            return await build_rsi_weather(project_root)
        except Exception as exc:  # noqa: BLE001 — never error-page the dashboard
            logger.exception("rsi weather composite failed")
            return {"generated_at": datetime.now(UTC).isoformat(), "error": _safe_error(exc)}
