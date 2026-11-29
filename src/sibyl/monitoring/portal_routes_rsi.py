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
  by a re-score, so the two columns can differ, and the page shows both. Rounds only the archive
  holds (a refusal tombstone) are in the timeline too.
- **A Bonferroni fallback** (the round's matrix fails ``_matrix_problem``) shows
  ``method: bonferroni`` and NO crit, exactly as the gate records it.

The route only reads. It never saves the tournament state (a test pins the state's sha256
across a call), never registers, promotes or retires a θ, and opens PG read-only. Non-finite
gate values (a degenerate round's crit is +inf) become ``null`` plus a named reason.

Cost and consistency:

- **Acquisition** (the clock, the state's bytes, the registry rows, a cheap newest-verdict
  probe) runs once per ``ACQUIRE_TTL_S`` for every caller (single-flight).
- **The freeze fails closed.** While the weekly round service runs, or when the clock cannot
  be read, nothing is computed: the last stable snapshot is served with its own provenance,
  or an error when there is none. The round writes the state several times per run.
- **One set of inputs per number.** The state bytes are hashed and parsed once, the registry
  rows the gate reads are the rows the cache key hashed, and the provenance served is the
  provenance the numbers were computed from.
- **Bounded compute.** The gate work runs in a worker thread with a timeout; a timed-out
  computation keeps running and its result serves the next request.
- **Errors are redacted.** Public payloads carry logical source ids and bounded codes; the
  detail is logged server-side.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import importlib.util
import json
import logging
import math
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
#: The #2498 re-score runbook: only its pure rule check, constants and identity digest are read.
_RESCORE_PATH = _REPO_ROOT / "scripts" / "weather_rescore_round.py"
_MISSING_LEG_RE = re.compile(r"\bmissing_leg_events=(\d+)\b")
#: The weather books (R3's own table: name, ledger domain, the config each unit runs).
_CHECK_R3_PATH = _REPO_ROOT / "scripts" / "check_r3.py"
_TRIPS_LIMIT = 5
#: The state's logical id in public payloads (never a filesystem path outside the project).
STATE_SOURCE = "weather_v3_state"
CLOCK_TIMEOUT_S = 10.0
_ARCHIVE_TIMEOUT_MS = 10_000
#: Every caller within this window shares one acquisition (and so one refresh).
ACQUIRE_TTL_S = 15.0
#: A gate computation that takes longer is reported as a timeout (and keeps running).
COMPUTE_TIMEOUT_S = 30.0
STRADDLE_TIMER = "sibyl-weather-straddle.timer"
STRADDLE_SERVICE = "sibyl-weather-straddle.service"
#: The straddle unit's own exit legend (``SuccessExitStatus=0 42``).
_STRADDLE_EXIT = {0: "clean", 42: "detected and paged"}
_N_LIVE_RE = re.compile(r"max-stat over (\d+) of (\d+) θ")
_ZERO_SE_REASON = "no bound: the gate excluded this θ (zero se)"
_G6_NOTE = (
    "not recomputed off-round: the round reads R2 at round time (the archived verdict holds it)"
)
#: A short code from an archive row is shown only when it is a bounded identifier.
_SAFE_CODE_RE = re.compile(r"[a-z0-9_:.-]{1,64}")
_FROZEN_RUNNING = "round running; no stable snapshot"
_FROZEN_UNKNOWN = "round clock unknown; no stable snapshot"

#: The gate composite, content-addressed: a new state, registry or archived run is a new key.
GATE_TTL_S = 3600.0
_GATE_CACHE = SingleFlightTTL(ttl_seconds=GATE_TTL_S)
_ACQUIRE = SingleFlightTTL(ttl_seconds=ACQUIRE_TTL_S)
#: The operational sections (books, incidents, recorders, post-flip), each read once per
#: ``ACQUIRE_TTL_S`` for every caller.
_OPS = SingleFlightTTL(ttl_seconds=ACQUIRE_TTL_S)
#: Gate computations by cache key, with their event loop: every generation that outlived its
#: request, running or finished and unclaimed (#2576, ``_bounded_compute``).
_COMPUTES: dict[str, _Compute] = {}
#: Every gate computation whose worker thread is still running, timed out or not. A thread
#: cannot be cancelled, so no request starts one while ``_MAX_GATE_THREADS`` run: hung threads
#: must never fill the worker pool every other ``to_thread`` read shares.
_RUNNING: set[asyncio.Future[Any]] = set()
_MAX_GATE_THREADS = 2
_LAST_STABLE: dict[str, Any] | None = None
_LAST_STABLE_LOCK = threading.Lock()
_SCRIPTS: dict[str, ModuleType] = {}
_SCRIPTS_LOCK = threading.Lock()
#: One RSI PG transaction at a time, across the worker threads (``_read_only``).
_PG_LOCK = threading.Lock()
_CODE_SHA: str | None = None


def _reset_rsi_cache(*, acquire_ttl_s: float | None = None) -> None:
    """Test helper — drop every RSI cache and the last stable snapshot (optionally with a
    different acquisition TTL: a negative one makes every read acquire afresh)."""
    global _LAST_STABLE, _GATE_CACHE, _ACQUIRE, _OPS
    ttl = ACQUIRE_TTL_S if acquire_ttl_s is None else acquire_ttl_s
    # Rebuilt, never cleared: ``clear()`` leaves a pending load to land in the next test.
    _GATE_CACHE = SingleFlightTTL(ttl_seconds=GATE_TTL_S)
    _ACQUIRE = SingleFlightTTL(ttl_seconds=ttl)
    _OPS = SingleFlightTTL(ttl_seconds=ttl)
    _COMPUTES.clear()
    _RUNNING.clear()
    with _LAST_STABLE_LOCK:
        _LAST_STABLE = None
    with _KS_CACHE_LOCK:
        _KS_CACHE.clear()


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


def _ops_db() -> Any:
    """The PG handle for the operational reads (kill-switch trips, incidents, look-1), or
    None when PG is unreachable. Every read through it is a READ ONLY transaction."""
    from sibyl.monitoring import portal_routes

    return portal_routes._try_pg()


def _book_config(path: str) -> Any:
    """A weather book's config, loaded as the unit's ``sibyl run --config <path>`` loads it."""
    from sibyl.config.loader import load_config

    return load_config(path)


def _read_state_bytes(path: Path) -> bytes | None:
    """The state file's bytes, read ONCE per acquisition (None when it does not exist)."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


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


def _safe_code(value: Any) -> str | None:
    """A code from an archive row, only when it is a bounded identifier (never free text)."""
    return value if isinstance(value, str) and _SAFE_CODE_RE.fullmatch(value) else None


def _load_script(path: Path, name: str, *, register: bool = False) -> ModuleType:
    """A repo script, loaded once from the deployed checkout under a private module name.

    ``register`` puts the module in ``sys.modules`` first, which a script whose dataclasses
    resolve their annotations through it needs (``check_r3``)."""
    with _SCRIPTS_LOCK:
        module = _SCRIPTS.get(name)
        if module is None:
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"cannot load {path}")
            module = importlib.util.module_from_spec(spec)
            if register:
                sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                if register:
                    sys.modules.pop(name, None)
                raise
            _SCRIPTS[name] = module
        return module


def _probe() -> ModuleType:
    """``scripts/check_v111_weather.py`` (no import-time side effects; its ``gather()`` writes
    ``PGOPTIONS`` and is never called here)."""
    return _load_script(_PROBE_PATH, "_rsi_check_v111_weather")


def _rescore_script() -> ModuleType:
    """``scripts/weather_rescore_round.py`` (stdlib-only at import). Only ``_rule_problem``,
    ``_bits``, ``_finite``, ``identity_digest``, ``APPROVED_CHANGES`` and
    ``RULE_IDENTITY_BASELINE`` are read: its lock, backup, unit, registry and child-process
    paths are never called."""
    return _load_script(_RESCORE_PATH, "_rsi_weather_rescore_round")


def _check_r3() -> ModuleType:
    """``scripts/check_r3.py``, for its ``BOOKS`` table only (the weather books, by config).
    Its import puts the repo's ``src`` on ``sys.path`` (already importable here); its
    ``check``/``run``/``main`` read PG without a read-only guard and are never called."""
    return _load_script(_CHECK_R3_PATH, "_rsi_check_r3", register=True)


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


def _state_identity(path: Path, project_root: Path, raw: bytes | None) -> dict[str, Any]:
    """The identity of the bytes the numbers are computed from: the logical source, the
    path only when it is inside the project, and the sha256 of exactly those bytes."""
    ident: dict[str, Any] = {
        "source": STATE_SOURCE,
        "path": str(path.relative_to(project_root)) if path.is_relative_to(project_root) else None,
        "exists": raw is not None,
    }
    if raw is None:
        return ident
    ident.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
    try:
        ident["mtime"] = _iso(datetime.fromtimestamp(path.stat().st_mtime, tz=UTC))
    except OSError:
        ident["mtime"] = None
    return ident


class _StateBytes:
    """The state's bytes as the source ``TournamentState.load`` reads (``exists`` and
    ``read_text``): the gate parses exactly the bytes whose sha256 the page shows."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def exists(self) -> bool:
        return True

    def read_text(self) -> str:
        return self._raw.decode("utf-8")


class _FrozenRegistry:
    """The weather registry rows read once at acquisition. ``list_all`` is all the gate's
    ``_family_evidence`` reads, so K, the digests and the cache key all come from one read."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = list(rows)

    def list_all(self, domain: str | None = None) -> list[Any]:
        return [r for r in self._rows if domain is None or getattr(r, "domain", None) == domain]


class _UnreadableRegistry:
    """The registry could not be read at acquisition: the gate reports K unreadable."""

    def list_all(self, domain: str | None = None) -> list[Any]:
        raise RuntimeError("the registry was unreadable at acquisition")


@contextmanager
def _read_only(db: Any) -> Iterator[Any]:
    """A cursor in ONE READ ONLY transaction with a statement timeout. On an autocommit
    connection ``SET TRANSACTION`` would cover only itself, so one is refused.

    Thread safety: each call borrows its own connection (``SibylDatabase.get_connection`` is
    a ``ThreadedConnectionPool``), and ``_PG_LOCK`` runs the route's transactions one at a
    time across the worker threads, so no two sections ever use PG at once."""
    with _PG_LOCK, db.get_connection() as conn:
        if getattr(conn, "autocommit", False) is True:
            raise RuntimeError("an autocommit connection cannot hold a READ ONLY transaction")
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {_ARCHIVE_TIMEOUT_MS}")
            yield cur


# ---------------------------------------------------------------- units (read-only verb)


def show_unit(
    runner: Callable[[list[str], float], Any], unit: str, props: tuple[str, ...]
) -> dict[str, Any]:
    """One user-scope unit's properties through ``systemctl --user show`` (a read-only verb).

    ``LoadState`` is always read: for a unit the manager does not have, ``show`` answers
    inactive/dead exactly as for a stopped one, and only ``LoadState=not-found`` tells them
    apart. A property ``show`` did not answer is listed in ``unread``, never defaulted."""
    wanted = ("LoadState", *(p for p in props if p != "LoadState"))
    res = runner(
        ["systemctl", "--user", "show", unit, f"--property={','.join(wanted)}"], CLOCK_TIMEOUT_S
    )
    if getattr(res, "timed_out", False):
        return {"error": f"systemctl show {unit} timed out"}
    if res.returncode != 0:
        return {"error": f"systemctl show {unit} exited {res.returncode}"}
    out: dict[str, Any] = {}
    for line in (res.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and key in wanted:
            out[key] = value
    unread = [p for p in wanted if p not in out]
    if unread:
        out["unread"] = unread
    return out


# ---------------------------------------------------------------- the projection


def earliest_flip(streak: int, required: int, next_round: datetime | None) -> dict[str, Any]:
    """The earliest round θ could complete its streak, IF it passes every round from
    ``next_round`` on. A projection from the gate's streak and the clock, never a gate output.

    The round timer is ``Mon 02:30 America/New_York`` plus a random delay: the next round is
    the timer's own draw, and each later one is advanced in New York wall time and shown as its
    window (02:30 to 03:00 local), so a round across a DST change keeps its local time. A failed
    round resets the streak to 0.
    """
    from zoneinfo import ZoneInfo

    from sibyl.doctor.probes import weather_straddle as ws

    if streak >= required:
        return {
            "at": None,
            "window_end": None,
            "status": "streak_complete",
            "rounds_needed": 0,
            "detail": "the streak is complete: G4-G6 decide at the next round",
        }
    needed = required - streak
    if next_round is None:
        return {
            "at": None,
            "window_end": None,
            "status": "unknown",
            "rounds_needed": needed,
            "detail": "the next round's time is unknown",
        }
    if needed == 1:
        return {
            "at": _iso(next_round),
            "window_end": None,
            "status": "projection",
            "rounds_needed": 1,
            "detail": "1 more passing round: the next one",
        }
    local = next_round.astimezone(ZoneInfo(ws.ROUND_TZ))
    # Aware + timedelta is wall-clock arithmetic for a ZoneInfo zone: the offset is
    # recomputed for the new local time, so 02:30 stays 02:30 across a DST change.
    week = local + timedelta(days=ws.ROUND_WINDOW_DAYS * (needed - 1))
    start = week.replace(
        hour=ws.ROUND_LOCAL_TIME.hour, minute=ws.ROUND_LOCAL_TIME.minute, second=0, microsecond=0
    )
    return {
        "at": _iso(start),
        "window_end": _iso(start + ws.ROUND_RANDOMIZED_DELAY),
        "status": "projection",
        "rounds_needed": needed,
        "detail": f"{needed} more passing rounds, from the round at {_iso(next_round)}",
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


def clock_state(clock: dict[str, Any]) -> str:
    """``stable`` (the round service's state was read, and it is not running), ``running``,
    or ``unknown`` (the clock or the service state could not be read)."""
    if not isinstance(clock, dict) or "error" in clock or clock.get("service_state") is None:
        return "unknown"
    return "running" if clock.get("running") is True else "stable"


def _read_straddle(runner: Callable[[list[str], float], Any], ws: ModuleType) -> dict[str, Any]:
    """The #2436 straddle tripwire's timer and its last run: ``Result`` (success covers the
    unit's ``SuccessExitStatus=0 42``), ``ExecMainStatus`` with the unit's own legend, and when
    that run started. A unit that never ran has no start time and is not "clean"."""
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
    props = show_unit(
        runner, STRADDLE_SERVICE, ("Result", "ExecMainStatus", "ExecMainStartTimestamp")
    )
    raw = str(props.get("ExecMainStatus", ""))
    status = int(raw) if raw.lstrip("-").isdigit() else None
    out["result"] = props.get("Result")
    out["last_exit"] = status
    out["last_start"] = props.get("ExecMainStartTimestamp") or None
    if "error" in props or status is None or out["result"] is None:
        meaning = "unread"
    elif not out["last_start"]:
        meaning = "never run"
    elif out["result"] == "success" and status in _STRADDLE_EXIT:
        meaning = _STRADDLE_EXIT[status]
    else:
        meaning = f"broken (Result={out['result']}, exit {status})"
    out["last_exit_meaning"] = meaning
    return out


# ---------------------------------------------------------------- the PG archive (read-only)


def read_newest_verdict(db: Any) -> dict[str, Any]:
    """The cheap cache-key probe: the newest ``family_run`` verdict id and the row count,
    over exactly the rows the probe's own ``_ROWS_SQL`` selects (READ ONLY)."""
    probe = _probe()
    with _read_only(db) as cur:
        cur.execute(
            f"SELECT max(verdict_id), count(*) FROM ({probe._ROWS_SQL}) AS family_runs",
            (probe.PINNED_BAR_DIGEST,),
        )
        row = cur.fetchone()
    return {
        "max_verdict_id": None if row is None else row[0],
        "n_rows": None if row is None else row[1],
    }


def read_archive(db: Any) -> dict[str, Any]:
    """The weekly ``family_run`` rows by round, newest verdict per ``as_of`` (READ ONLY).

    Returns ``{"by_round": {round_at: run}, "max_verdict_id", "unattributed",
    "newest_unreadable"}``. Each row is judged as the probe judges it: ``_as_object``, the
    canonical-UTC ``as_of``, then a refusal (by reason_code OR a ``refused`` key, before any
    shape check: ``_refusal``), then ``_shape_problem``. A run is ``archived`` (with its
    members), ``refused`` or ``corrupt``. A row whose round cannot be read is listed in
    ``unattributed`` with a bounded code, never dropped; ``newest_unreadable`` is the probe's
    own ``pick_run`` corrupt row. Free text from a row (a reason, an ``as_of``) is logged here
    and never returned.
    """
    from sibyl.research.tournament import _utc_round_at

    probe = _probe()
    with _read_only(db) as cur:
        cur.execute(probe._ROWS_SQL, (probe.PINNED_BAR_DIGEST,))
        # Newest verdict first, whatever order the driver returns (the SQL also orders so).
        rows = sorted(cur.fetchall(), key=lambda row: row[0], reverse=True)
    by_round: dict[str, dict[str, Any]] = {}
    unattributed: list[dict[str, Any]] = []
    for verdict_id, reason_code, detail_type, raw, _bar, decided_at, _key in rows:
        detail, why = probe._as_object(detail_type, raw)
        round_at = None
        code = "detail_not_object"
        if detail is not None:
            as_of = detail.get("as_of")
            if probe._canonical_utc(as_of) is None:
                code, why = "as_of_not_canonical", f"as_of {as_of!r} is not canonical UTC"
            else:
                round_at = _utc_round_at(str(as_of))
        if round_at is None:
            logger.warning("rsi: family_run verdict %s unattributed: %s", verdict_id, why)
            unattributed.append({"verdict_id": verdict_id, "code": code})
            continue
        if round_at in by_round:  # rows come newest verdict first
            continue
        run: dict[str, Any] = {
            "verdict_id": verdict_id,
            "reason_code": _safe_code(reason_code),
            "decided_at": None if decided_at is None else str(decided_at),
        }
        refused = probe._refusal({"reason_code": reason_code}, detail)
        problem = probe._shape_problem(detail)
        if refused is not None:
            logger.info("rsi: family_run verdict %s is a refusal: %s", verdict_id, refused)
            run.update(state="refused", refused=_safe_code(detail.get("refused")))
        elif problem is not None:
            logger.warning("rsi: family_run verdict %s is corrupt: %s", verdict_id, problem)
            run.update(state="corrupt", code="shape_problem")
        else:
            run["state"] = "archived"
            run["members"] = {
                m.get("digest"): m
                for m in detail.get("family", [])
                if isinstance(m, dict) and m.get("digest")
            }
        by_round[round_at] = run
    corrupt = probe.pick_run(list(rows))["corrupt_row"]
    codes = {u["verdict_id"]: u["code"] for u in unattributed}
    return {
        "by_round": by_round,
        "max_verdict_id": max((r[0] for r in rows), default=None),
        "unattributed": unattributed,
        "newest_unreadable": None
        if corrupt is None
        else {
            "verdict_id": corrupt["verdict_id"],
            "code": codes.get(corrupt["verdict_id"], "unreadable"),
        },
    }


def _archived_member(run: dict[str, Any] | None, digest: str, round_at: str) -> dict[str, Any]:
    from sibyl.research.tournament import _utc_round_at

    if run is None:
        return {"state": "no_archive"}
    if run["state"] != "archived":
        return {"state": run["state"]}  # refused or corrupt
    member = run["members"].get(digest)
    if member is None:
        return {"state": "not_in_run"}
    judged = member.get("judged")
    if not isinstance(judged, dict) or _utc_round_at(str(judged.get("round_at"))) != round_at:
        return {"state": "not_judged", "decision": _safe_code(member.get("decision"))}
    return {
        "state": "judged",
        "method": _safe_code(judged.get("method")),
        "crit": _as_float(judged.get("crit")),
        "lb": _as_float(judged.get("lb")),
        "passed": judged.get("passed") is True,
        "code": _safe_code(judged.get("code")),
        "mean": _as_float(judged.get("mean")),
    }


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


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
        or (None if bound.lb is not None or bound.method == "none" else _ZERO_SE_REASON),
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
        if "bonferroni" in methods:
            why = "the gate fell back to Bonferroni: no max-stat crit"
        elif views and all(v["lb_reason"] == _ZERO_SE_REASON for v in views):
            why = "no θ is live (zero se)"
        else:
            why = "no θ was judged by the max-stat at this round"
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


def _rescore_status(
    t: Any,
    at: str,
    raw: Any,
    parses: bool,
    per_theta: list[dict[str, Any]],
    utc_round_at: Callable[[Any], str | None],
    older_under: bool,
) -> dict[str, Any]:
    """§3: is this round's persisted matrix under #2498's identity-baseline rule?

    Inferred from the matrix by the runbook's own ``_rule_problem`` (each event's b_base
    bitwise equal to the identity θ's row), never from where a backup sits (the runbook
    archives backups away), and never "declared": no producer writes a rule log. Being under
    the rule is not being re-scored: a round first recorded by post-#2498 code meets it as
    recorded, so re-runs are shown separately, from the raw records at the round.

    A round not under the rule is a re-score PENDING (its crit is the pre-rule one). It is
    ``next_in_line`` when the runbook's own matrix-side checks would let it go now: the
    identity row is in its matrix and every older state round is under the rule (oldest
    first, ``approved_rule``). The runbook's scorer probe is not run here.
    """
    rs = _rescore_script()
    identity = rs.identity_digest()
    why = rs._rule_problem(raw, identity)
    events = None
    row = (raw.get("b_ch") or {}).get(identity) if parses and isinstance(raw, dict) else None
    if row is not None:
        pairs = list(zip(raw["events"], row, strict=True))
        same = sum(
            1
            for e, b in pairs
            if rs._finite(e[1]) and rs._finite(b) and rs._bits(e[1]) == rs._bits(b)
        )
        events = [same, len(pairs)]
    baselines = {n for n, s in t.state.challengers.items() if t._is_baseline(n, s)}
    counts: dict[str, int] = {}
    baseline_notes: str | None = None
    for rec in t.state.rounds:  # raw records: a re-run APPENDS (rounds_for keeps the last)
        if utc_round_at(rec.get("round_at")) != at:
            continue
        name = str(rec.get("challenger_name"))
        counts[name] = counts.get(name, 0) + 1
        if name in baselines:
            baseline_notes = str(rec.get("notes") or "")
    rerun = any(n > 1 for n in counts.values())
    token = _MISSING_LEG_RE.search(baseline_notes) if baseline_notes is not None else None
    ident = next((r.get("current") or {} for r in per_theta if r.get("digest") == identity), {})
    in_max = None
    if ident.get("state") == "judged" and ident.get("method") == "maxstat":
        in_max = ident.get("lb_reason") != _ZERO_SE_REASON
    rule = rs.RULE_IDENTITY_BASELINE
    under = why is None
    if under:
        status = f"re-run; under the {rule} rule" if rerun else f"under the {rule} rule as recorded"
    else:
        status = f"re-score pending: not under the {rule} rule" + (
            " (re-run under another rule)" if rerun else ""
        )
    return {
        "rule": rule,
        "basis": "inferred from the matrix",
        "under_rule": under,
        "pending": not under,
        "next_in_line": not under and row is not None and older_under,
        # Why a pending round is not next, in the runbook's own order of checks.
        "next_reason": None
        if under
        else "no_valid_matrix"
        if not parses or not isinstance(raw, dict)
        else "no_identity_row"
        if row is None
        else "older_pending"
        if not older_under
        else None,
        "why_not": why,
        "status": status,
        "identity12": identity[:12],
        "identity_events": events,
        "identity_in_max": in_max,
        "records_at_round": {
            "challengers": len(counts),
            "min": min(counts.values(), default=0),
            "max": max(counts.values(), default=0),
        },
        "rerun": rerun,
        "approved_constants": at in rs.APPROVED_CHANGES,
        # Written only when the count is > 0: absence is "absent", never 0.
        "baseline_missing_leg_events": (
            None if baseline_notes is None else int(token.group(1)) if token else "absent"
        ),
    }


def _eligibility(
    name: str,
    s: dict[str, Any],
    status: str | None,
    control: bool,
    shadow_holders: list[str],
) -> str | None:
    """Why θ cannot flip at the next rounds (None when it can): a flip is projected only for
    an active, unpromoted θ while the weather shadow tier is free."""
    if control:
        return "the incumbent's identity copy (control): it cannot beat itself"
    if s.get("active", True) is False:
        return "inactive in the tournament"
    if status in ("shadow_production", "paper_active", "production"):
        return f"already promoted ({status})"
    if status == "deprecated":
        return "retired in the registry"
    held = [h for h in shadow_holders if h != name]
    if held:
        return f"withheld: the weather shadow tier is held by {held[0]}"
    return None


def compute_gate(
    project_root: Path,
    raw: bytes | None,
    registry: Any,
    archive: dict[str, Any] | None,
    archive_error: str | None,
) -> dict[str, Any]:
    """§1 rounds and §2 θ, from the gate's own read path over the given state bytes and
    registry rows. Pure reads; runs in a worker thread."""
    from sibyl.research import tournament as T
    from sibyl.research import weather_paired_gate as pg
    from sibyl.research import weather_predictor as wp

    path = state_path(project_root)
    if raw is None:
        raise StateMissing("state file missing")
    t = T.WeatherTournament(state_path=path)
    # The bytes the provenance hashed, not a second read of the file.
    t.state = T.TournamentState.load(_StateBytes(raw))  # type: ignore[arg-type]
    t.trials_registry = registry
    bar = t.PROMOTION_BAR
    spec = T.paired_gate_spec(bar)
    if spec is None:
        raise RuntimeError(f"bar {bar.version} declares no paired gate")
    k, family = t._family_evidence()
    control_digest = wp.predictor_digest(wp.canonical_predictor(1.0, 0.0))
    matrices = {(T._utc_round_at(at) or at): m for at, m in t.state.family_matrices.items()}
    thetas = [(n, s) for n, s in sorted(t.state.challengers.items()) if not t._is_baseline(n, s)]
    records = {n: t.rounds_for(n) for n, _ in thetas}
    by_round = (archive or {}).get("by_round", {})

    def canon(at: str) -> str:
        return T._utc_round_at(at) or at

    state_rounds = set(matrices) | {canon(r.round_at) for recs in records.values() for r in recs}
    round_ats = sorted(state_rounds | set(by_round))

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
            "control": digest == control_digest,
        }

    rounds: list[dict[str, Any]] = []
    older_under = True
    for at in round_ats:
        raw_matrix = matrices.get(at)
        fm = pg._dated_matrix(pg.parse_matrix(raw_matrix)) if raw_matrix is not None else None
        keys = [e[0] for e in fm.events] if fm is not None else []
        run = by_round.get(at)
        per_theta, views, raw_crits, contest = [], [], [], []
        for name, s in thetas:
            digest = s.get("predictor_digest")
            row = theta_meta(name, s)
            mine = [r for r in records[name] if canon(r.round_at) <= at]
            if not digest or not any(canon(r.round_at) == at for r in mine):
                row.update(
                    current={"state": "no_record"},
                    archived=_archived_member(run, digest or "", at),
                    archive_state="n/a",
                )
                per_theta.append(row)
                continue
            inputs = [
                pg.RoundInput(r.round_at, r.ic, r.paired, matrices.get(canon(r.round_at)))
                for r in mine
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
            if judged is None or canon(judged.round_at) != at:
                row["current"] = {"state": "not_judged", "code": stop, "detail": why}
            else:
                view = _bound_view(judged.bound, spec.delta)
                views.append(view)
                if not row["control"]:
                    contest.append(view)
                if judged.bound.method == "maxstat" and judged.bound.crit is not None:
                    raw_crits.append(judged.bound.crit)
                row["current"] = {"state": "judged", **view}
            archived = _archived_member(run, digest, at)
            row["archived"] = archived
            row["archive_state"] = _compare(row["current"], archived)
            per_theta.append(row)
        summary = _round_summary(views, raw_crits)
        # The control (the incumbent's identity copy) is never the "best" challenger.
        lbs = [v["lb_minus_delta"] for v in contest if v["lb_minus_delta"] is not None]
        try:
            rescore = _rescore_status(
                t, at, raw_matrix, fm is not None, per_theta, T._utc_round_at, older_under
            )
        except Exception as exc:  # noqa: BLE001 — §3 fails alone; §1 and §2 still render
            logger.warning("rsi: re-score status unreadable", exc_info=True)
            # Fail CLOSED: compliance with the rule is not established, so the round's
            # crit is still pre-rule as far as the page knows.
            rescore = {
                "error": _safe_error(exc),
                "under_rule": None,
                "pending": True,
                "next_in_line": False,
                "next_reason": "status_unavailable",
                "status": "re-score pending / status unavailable",
            }
        if at in state_rounds:  # oldest first, over the rounds the state holds
            older_under = older_under and rescore.get("under_rule") is True
        rounds.append(
            {
                "round_at": at,
                "in_state": at in state_rounds,
                "has_matrix": raw_matrix is not None,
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
                "rescore": rescore,
                "thetas": per_theta,
            }
        )

    scored = [r["round_at"] for r in rounds if r["n_judged"]]
    newest_state = max(state_rounds, default=None)
    newest_archive = max(by_round, default=None)
    timeline = {
        "latest_attempted": round_ats[-1] if round_ats else None,
        "latest_scored": scored[-1] if scored else None,
        "newest_in_state": newest_state,
        "newest_in_archive": newest_archive,
        "archive_newer_than_state": newest_archive is not None
        and (newest_state is None or newest_archive > newest_state),
    }

    rows = registry.list_all(domain="weather") if isinstance(registry, _FrozenRegistry) else []
    shadow_holders = sorted(r.model_id for r in rows if r.status == "shadow_production")
    statuses = _registry_statuses(registry, wp)
    theta_now: list[dict[str, Any]] = []
    for name, s in thetas:
        row = theta_meta(name, s)
        status = statuses.get(row["digest"]) if statuses is not None else None
        row.update(
            active=s.get("active", True),
            deactivated_at=s.get("deactivated_at"),
            registered_at=s.get("registered_at"),
            registry_status=status,
        )
        v = t._paired_verdict(name, spec)
        judged = v.snapshot.get("judged") if isinstance(v.snapshot, dict) else None
        _kept, floor_code, floor_detail = pg.evidence_floor(v.streak, spec)
        row.update(
            code=v.code,
            # G2-G5 met: G6 is R2 at round time, which only the round script reads.
            code_note=_G6_NOTE if v.code == pg.R2_UNMEASURED else None,
            detail=v.detail,
            streak=len(v.streak),
            streak_required=bar.streak_required,
            streak_rounds=[sr.round_at for sr in v.streak],
            judged=_snapshot_view(judged, spec.delta),
            g4={"code": floor_code, "detail": floor_detail},
            g6=_G6_NOTE,
            ineligible=_eligibility(name, s, status, row["control"], shadow_holders),
        )
        theta_now.append(row)

    return {
        "rounds": rounds,
        "thetas": theta_now,
        "timeline": timeline,
        "k": k,
        "n_family_digests": None if family is None else len(family),
        "control12": control_digest[:12],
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
    """How the archived judgement compares with the current one (same / differs / not_judged),
    or the archive's own state when it holds no judgement (refused, corrupt, not_in_run)."""
    if archived.get("state") != "judged":
        return str(archived.get("state", "n/a"))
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
    out = {k: run[k] for k in ("verdict_id", "reason_code", "decided_at", "state") if k in run}
    for k in ("refused", "code"):
        if run.get(k) is not None:
            out[k] = run[k]
    return out


# ---------------------------------------------------------------- acquisition (single-flight)


def _registry_key(rows: list[Any] | None) -> str:
    """Every gate-relevant registry identity: each weather row's id, version, status and
    digest. K counts a family row without a digest on its own, and a flip moves a status."""
    if rows is None:
        return "registry-unreadable"
    lines = sorted(
        "|".join(
            str(x)
            for x in (
                getattr(r, "model_id", None),
                getattr(r, "version", None),
                getattr(r, "status", None),
                (getattr(r, "metrics", None) or {}).get("config_hash"),
                ",".join(sorted(getattr(r, "tags", None) or [])),
            )
        )
        for r in rows
    )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]


def acquire(
    project_root: Path, runner: Callable[[list[str], float], Any], now: datetime
) -> dict[str, Any]:
    """The cheap reads behind the cache key: the clock first; and, only when the round is
    not running and the clock was read, the state's bytes, the weather registry rows and the
    newest ``family_run`` verdict id. The full archive is parsed only on a recompute."""
    try:
        clock: dict[str, Any] = read_clock(runner, now)
    except Exception as exc:  # noqa: BLE001 — an unread clock freezes the page
        clock = {"error": _safe_error(exc)}
    acq: dict[str, Any] = {"at": now.isoformat(), "clock": clock, "clock_state": clock_state(clock)}
    if acq["clock_state"] != "stable":
        return acq
    path = state_path(project_root)
    raw, ident = None, {"source": STATE_SOURCE}
    try:
        raw = _read_state_bytes(path)
        ident = _state_identity(path, project_root, raw)
    except OSError as exc:
        ident = {"source": STATE_SOURCE, "error": _safe_error(exc)}
    rows: list[Any] | None = None
    registry_error = None
    try:
        rows = list(_registry(project_root).list_all(domain="weather"))
    except Exception as exc:  # noqa: BLE001 — the gate reports K unreadable
        registry_error = _safe_error(exc)
    newest, archive_error = None, None
    try:
        db = _archive_db()
        if db is None:
            archive_error = "PG unreachable: the archived column is not shown"
        else:
            newest = read_newest_verdict(db)
    except Exception as exc:  # noqa: BLE001 — the current column still renders
        archive_error = _safe_error(exc)
    acq.update(
        raw=raw,
        ident=ident,
        rows=rows,
        registry_error=registry_error,
        newest=newest,
        archive_error=archive_error,
        key="|".join(
            [
                ident.get("sha256") or ("unreadable" if "error" in ident else "missing"),
                _registry_key(rows),
                str((newest or {}).get("max_verdict_id")),
                str((newest or {}).get("n_rows")),
                "pg" if newest is not None else "nopg",
            ]
        ),
    )
    return acq


# ---------------------------------------------------------------- the gate sections


def _error_sections(message: str, provenance: dict[str, Any] | None) -> dict[str, Any]:
    err = {"error": message}
    return {
        "rounds": err,
        "thetas": err,
        "timeline": err,
        "gate": None,
        "clock": None,
        "provenance": provenance or {},
        "computed_at": None,
    }


def _gate_sections(project_root: Path, acq: dict[str, Any]) -> dict[str, Any]:
    """§1 and §2 from one acquisition, with the provenance of exactly those inputs. Each
    failure becomes ``{error}``, never an empty list."""
    computed_at = datetime.now(UTC).isoformat()
    archive, archive_error = None, acq["archive_error"]
    if archive_error is None:
        try:
            db = _archive_db()
            if db is None:
                archive_error = "PG unreachable: the archived column is not shown"
            else:
                archive = read_archive(db)
        except Exception as exc:  # noqa: BLE001 — the current column still renders
            archive_error = _safe_error(exc)
    rows = acq["rows"]
    provenance = {
        "state": acq["ident"],
        "cache_key": acq["key"],
        "acquired_at": acq["at"],
        "computed_at": computed_at,
        "n_registry_rows": None if rows is None else len(rows),
        "registry_error": acq["registry_error"],
        "archive_error": archive_error,
        "archive_max_verdict_id": (archive or {}).get("max_verdict_id"),
        "archive_unattributed": (archive or {}).get("unattributed"),
        "archive_newest_unreadable": (archive or {}).get("newest_unreadable"),
    }
    registry = _UnreadableRegistry() if rows is None else _FrozenRegistry(rows)
    if "error" in acq["ident"]:
        return _error_sections(
            f"{STATE_SOURCE}: state unreadable ({acq['ident']['error']})", provenance
        )
    try:
        gate = compute_gate(project_root, acq["raw"], registry, archive, archive_error)
    except StateMissing:
        return _error_sections(f"{STATE_SOURCE}: state file missing", provenance)
    except Exception as exc:  # noqa: BLE001 — never error-page the dashboard
        logger.exception("rsi: gate read failed")
        return _error_sections(_safe_error(exc), provenance)
    return {
        "rounds": gate.pop("rounds"),
        "thetas": gate.pop("thetas"),
        "timeline": gate.pop("timeline"),
        "gate": gate,
        "clock": acq["clock"],
        "provenance": provenance,
        "computed_at": computed_at,
    }


class ComputeTimeout(Exception):
    """The gate read is unavailable for this request; the message says why."""


@dataclasses.dataclass
class _Compute:
    """A key's gate computations in one event loop: each generation still running, or
    finished and not yet claimed."""

    loop: asyncio.AbstractEventLoop
    tasks: list[asyncio.Future[Any]] = dataclasses.field(default_factory=list)


def _retrieve(task: asyncio.Future[Any]) -> None:
    """Mark a finished computation's exception retrieved: a generation nobody awaits any more
    would otherwise make asyncio log "Task exception was never retrieved" when collected."""
    if not task.cancelled():
        task.exception()


def _start(project_root: Path, acq: dict[str, Any]) -> asyncio.Future[Any]:
    task = asyncio.ensure_future(asyncio.to_thread(_gate_sections, project_root, acq))
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    task.add_done_callback(_retrieve)
    return task


def _succeeded(task: asyncio.Future[Any]) -> bool:
    return not task.cancelled() and task.exception() is None


async def _bounded_compute(project_root: Path, acq: dict[str, Any]) -> dict[str, Any]:
    """The gate work in a worker thread, awaited for at most ``COMPUTE_TIMEOUT_S``.

    A computation that outlives its request keeps running (a thread cannot be cancelled) and
    stays on its key's record. The next request with that key, in the same event loop, takes
    the result of one that has finished. Otherwise it starts one more generation, if fewer
    than ``_MAX_GATE_THREADS`` gate threads are running, and waits on every running
    generation of its key, taking the first result. So a hung computation holds nothing, and
    a slow one still serves the request it finishes in. A key with nothing running and no
    room to start one is refused at once.

    No result means ``ComputeTimeout`` (timed out or refused, with the reason), or the
    computation's own exception when every generation the request waited on failed (#2576).
    """
    key = acq["key"]
    loop = asyncio.get_running_loop()
    entry = _COMPUTES.get(key)
    if entry is None or entry.loop is not loop:
        entry = _COMPUTES[key] = _Compute(loop)
    for other in [
        k
        for k, e in _COMPUTES.items()
        if k != key and (e.loop is not loop or all(t.done() for t in e.tasks))
    ]:
        _COMPUTES.pop(other, None)
    failure: BaseException | None = None
    for task in [t for t in entry.tasks if t.done()]:
        entry.tasks.remove(task)
        if _succeeded(task):
            return _claim(key, entry, task)
    if len(_RUNNING) < _MAX_GATE_THREADS:
        entry.tasks.append(_start(project_root, acq))
    elif not entry.tasks:
        _COMPUTES.pop(key, None)
        raise ComputeTimeout(f"unavailable: {len(_RUNNING)} gate reads are already running")
    deadline = loop.time() + COMPUTE_TIMEOUT_S
    while entry.tasks:
        # ``asyncio.wait`` never cancels what it waits on: on a timeout, or when this request
        # is cancelled, every generation keeps running and stays on the key's record.
        done, _ = await asyncio.wait(
            list(entry.tasks),
            timeout=max(0.0, deadline - loop.time()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise ComputeTimeout(
                f"timeout: the gate read did not finish in {COMPUTE_TIMEOUT_S:.0f} s"
            )
        for task in done:
            entry.tasks.remove(task)
        for task in done:
            if _succeeded(task):
                return _claim(key, entry, task)
            failure = task.exception() if not task.cancelled() else asyncio.CancelledError()
    if _COMPUTES.get(key) is entry:
        _COMPUTES.pop(key, None)
    assert failure is not None
    raise failure


def _claim(key: str, entry: _Compute, task: asyncio.Future[Any]) -> dict[str, Any]:
    """A generation's result, retiring the key's record. Any other generation of the key
    still running is let go: it stays counted in ``_RUNNING`` until its thread ends."""
    if _COMPUTES.get(key) is entry:
        _COMPUTES.pop(key, None)
    result: dict[str, Any] = task.result()
    return result


# ---------------------------------------------------------------- §7 books and kill switch


def kill_switch_config(risk: Any) -> Any:
    """``KillSwitchConfig`` from a book's ``[risk]``, field for field as
    ``cli/factory.create_risk_manager`` builds it (a test pins the two equal)."""
    from sibyl.risk.kill_switch import KillSwitchConfig

    return KillSwitchConfig(
        max_daily_loss_pct=risk.max_daily_loss_pct,
        max_drawdown_pct=risk.max_drawdown_pct,
        max_consecutive_errors=risk.max_consecutive_errors,
        rolling_realized_loss_enabled=risk.rolling_realized_loss_enabled,
        rolling_realized_loss_window_days=risk.rolling_realized_loss_window_days,
        max_rolling_realized_loss_pct=risk.max_rolling_realized_loss_pct,
        max_ruin_loss_pct=risk.max_ruin_loss_pct,
    )


def restored_kill_switch(block: dict[str, Any], risk: Any) -> Any:
    """The book's kill switch as its trader rebuilds it on boot: constructed as
    ``RiskManager`` constructs it for ``--domain weather``, then ``restore_state`` of the
    checkpoint's block. In memory only: no event bus, no audit trail, nothing persisted."""
    from sibyl.risk.kill_switch import KillSwitch
    from sibyl.risk.risk_manager import _resolve_day_basis

    ks = KillSwitch(
        initial_equity_cents=int(risk.bankroll_cents),
        config=kill_switch_config(risk),
        domain="weather",
        basis=_resolve_day_basis(risk.day_basis),
    )
    ks.restore_state(block)
    return ks


def _kill_switch_view(raw: bytes, risk: Any) -> dict[str, Any]:
    """Keyed on ``triggered`` (never ``tripped``, a key the checkpoint never carries). The
    checkpoint's historic ``drawdown.max_drawdown_pct`` is not distance-to-trip and is not
    shown; the drawdown beside the limit is the restored switch's own."""
    ck = json.loads(raw)
    block = ck.get("kill_switch") if isinstance(ck, dict) else None
    if not isinstance(block, dict):
        return {"error": "the checkpoint has no kill_switch block"}
    ks = restored_kill_switch(block, risk)
    status = ks.status()
    drawdown, drawdown_why = _number(ks.drawdown_pct)
    daily, daily_why = _number(ks.daily_pnl_pct)
    return {
        "triggered": bool(ks.is_triggered),
        "reason": ks.last_trigger_reason,
        "drawdown_pct": drawdown,
        "drawdown_reason": drawdown_why,
        "drawdown_limit": ks.effective_drawdown_limit,
        "daily_pnl_pct": daily,
        "daily_pnl_reason": daily_why,
        "daily_loss_limit": ks.effective_daily_loss_limit,
        "consecutive_errors": status.get("consecutive_errors"),
        "max_consecutive_errors": ks.config.max_consecutive_errors,
        "current_equity_cents": status.get("current_equity_cents"),
        "peak_equity_cents": status.get("peak_equity_cents"),
        "day_start_equity_cents": status.get("day_start_equity_cents"),
    }


#: Restored kill switches by (checkpoint bytes identity, hour, risk config): a triggered
#: restore logs a WARNING, so it runs once per checkpoint write, not once per poll.
_KS_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_KS_CACHE_LOCK = threading.Lock()


def _read_book(
    book: Any, project_root: Path, runner: Callable[[list[str], float], Any], now: datetime
) -> dict[str, Any]:
    unit = f"sibyl-{book.name}.service"
    out: dict[str, Any] = {
        "name": book.name,
        "ledger_domain": book.ledger_domain,
        "config": Path(book.config).name,  # a logical id: never an absolute path
        "unit": unit,
    }
    try:
        out["unit_state"] = show_unit(runner, unit, ("ActiveState", "SubState", "MainPID"))
    except Exception as exc:  # noqa: BLE001 — the kill switch still renders
        out["unit_state"] = {"error": _safe_error(exc)}
    try:
        cfg = _book_config(book.config)
        rel = str(cfg.trader.checkpoint_path or "")
        if not rel:
            out["kill_switch"] = {"error": "the book's config names no checkpoint_path"}
            return out
        path = Path(rel) if Path(rel).is_absolute() else project_root / rel
        out["checkpoint"] = Path(rel).name if Path(rel).is_absolute() else rel
        if not path.is_file():
            out["kill_switch"] = {"error": f"checkpoint missing ({book.name})"}
            return out
        st = path.stat()
        out["checkpoint_mtime"] = _iso(datetime.fromtimestamp(st.st_mtime, tz=UTC))
        out["checkpoint_age_s"] = round(max(0.0, now.timestamp() - st.st_mtime), 1)
        risk = cfg.risk
        key = (
            str(path),
            st.st_mtime_ns,
            st.st_size,
            int(now.timestamp() // 3600),  # restore_state reads the clock (day rollover)
            repr(kill_switch_config(risk)),
            risk.bankroll_cents,
            risk.day_basis,
        )
        with _KS_CACHE_LOCK:  # one restore per write, even across concurrent readers
            view = _KS_CACHE.get(key)
            if view is None:
                view = _kill_switch_view(path.read_bytes(), risk)
                if len(_KS_CACHE) >= 32:
                    _KS_CACHE.clear()
                _KS_CACHE[key] = view
        out["kill_switch"] = view
    except Exception as exc:  # noqa: BLE001 — one book fails alone
        logger.warning("rsi: book %s unreadable", book.name, exc_info=True)
        out["kill_switch"] = {"error": _safe_error(exc)}
    return out


_TRIPS_SQL = (
    "SELECT created_at, payload FROM sibyl_events WHERE channel = 'kill_switch' "
    "AND event_type = 'trip' AND domain = %s ORDER BY created_at DESC, id DESC LIMIT %s"
)
_TRIPS_COUNT_SQL = (
    "SELECT count(*) FROM sibyl_events WHERE channel = 'kill_switch' "
    "AND event_type = 'trip' AND domain = %s"
)


def read_trips(db: Any) -> dict[str, Any]:
    """The newest weather kill-switch trips, from PG ``sibyl_events`` (READ ONLY): the
    checkpoint carries no trip time. Both weather books write ``domain='weather'`` and a trip
    row names no book, so each trip is "weather (either book)"."""
    with _read_only(db) as cur:
        cur.execute(_TRIPS_SQL, ("weather", _TRIPS_LIMIT))
        rows = list(cur.fetchall())
        cur.execute(_TRIPS_COUNT_SQL, ("weather",))
        total = cur.fetchone()
    trips = []
    for created_at, payload in rows:
        p = json.loads(payload) if isinstance(payload, str) else payload
        p = p if isinstance(p, dict) else {}
        trips.append(
            {
                "at": _iso(created_at) if isinstance(created_at, datetime) else created_at,
                "reason": p.get("reason"),
                "value": _as_float(p.get("value")),
                "threshold": _as_float(p.get("threshold")),
            }
        )
    return {
        "trips": trips,
        "n_trips": None if total is None else int(total[0]),
        "attribution": "weather (either book): a trip row names no book",
    }


def read_books_section(
    project_root: Path, runner: Callable[[list[str], float], Any], now: datetime
) -> dict[str, Any]:
    """§7: each book in R3's own table (``check_r3.BOOKS``, never a ``paper_state_*`` glob,
    which also matches sidecar files), its unit, checkpoint age and kill switch, and the trip
    history. No halt or clear control: a weather book resets through #2501's gated path."""
    out: dict[str, Any] = {
        "source": "scripts/check_r3.py BOOKS",
        "books": [_read_book(b, project_root, runner, now) for b in _check_r3().BOOKS],
        "r3": "R3 settle health is read with the v1.1.1 scorecard (§5), not here",
    }
    try:
        db = _ops_db()
        out["last_trips"] = (
            {"error": "PG unreachable: the trip history is not shown"}
            if db is None
            else read_trips(db)
        )
    except Exception as exc:  # noqa: BLE001 — the books still render
        out["last_trips"] = {"error": _safe_error(exc)}
    return out


# ---------------------------------------------------------------- §7b incidents touching weather

#: The paging probes whose incidents are weather's. The straddle tripwire pages with
#: event_type 'system' and no domain, so its rows are found only by this tag.
_INCIDENT_PROBES = ["weather_straddle", "venue_rules", "venue_rules_captured"]
_INCIDENT_LIMIT = 50
_INCIDENT_MATCH = (
    "(domain = %(dom)s OR payload->'details'->>'probe' = ANY(%(probes)s)"
    " OR event_type ILIKE %(pat_w)s OR event_type ILIKE %(pat_s)s"
    " OR payload->>'message' ILIKE %(pat_w)s)"
)
_INCIDENT_COLUMNS = (
    "id",
    "event_type",
    "domain",
    "entity",
    "severity",
    "state",
    "first_seen_at",
    "last_seen_at",
    "occurrence_count",
    "closing",
    "message",
    "probe",
    "matched_by",
)


def _incident_sql() -> tuple[str, str]:
    from sibyl.monitoring.incident_store import _ACTIVE_STATES  # the store's own SQL fragment

    rows = (
        "SELECT id, event_type, domain, entity, severity, state, first_seen_at, last_seen_at,"
        " occurrence_count, recovery_pending_since IS NOT NULL AS closing,"
        " left(payload->>'message', 600) AS message, payload->'details'->>'probe' AS probe,"
        " CASE WHEN domain = %(dom)s THEN 'domain'"
        " WHEN payload->'details'->>'probe' = 'weather_straddle' THEN 'straddle'"
        " WHEN payload->'details'->>'probe' = ANY(%(probes)s) THEN 'probe'"
        " WHEN event_type ILIKE %(pat_w)s OR event_type ILIKE %(pat_s)s THEN 'event_type'"
        " ELSE 'message_text' END AS matched_by"
        f" FROM incidents WHERE state IN {_ACTIVE_STATES} AND {_INCIDENT_MATCH}"
        " ORDER BY (severity = 'critical') DESC, last_seen_at DESC, id DESC LIMIT %(limit)s"
    )
    count = (
        f"SELECT count(*) FILTER (WHERE {_INCIDENT_MATCH}), count(*)"
        f" FROM incidents WHERE state IN {_ACTIVE_STATES}"
    )
    return rows, count


def read_incidents(db: Any) -> dict[str, Any]:
    """§7b: active incidents touching weather (READ ONLY), each labelled with what matched
    it, plus the denominator. Matched by the domain column, a weather paging probe's tag, an
    event_type naming weather or the straddle, or (fuzzy, labelled) the message text.
    Kill-switch halts are not incidents and are not read here."""
    rows_sql, count_sql = _incident_sql()
    params = {
        "dom": "weather",
        "probes": _INCIDENT_PROBES,
        "pat_w": "%weather%",
        "pat_s": "%straddle%",
        "limit": _INCIDENT_LIMIT,
    }
    with _read_only(db) as cur:
        cur.execute(rows_sql, params)
        rows = list(cur.fetchall())
        cur.execute(count_sql, params)
        counts = cur.fetchone()
    items = [_incident_view(dict(zip(_INCIDENT_COLUMNS, row, strict=True))) for row in rows]
    return {
        "incidents": items,
        "n_weather": None if counts is None else int(counts[0]),
        "n_active": None if counts is None else int(counts[1]),
        "limit": _INCIDENT_LIMIT,
    }


#: Credential words: a key may carry ``PREFIX_`` segments and a ``_suffix`` (KALSHI_API_KEY,
#: SIBYL_SLACK_TOKEN, secret_key, tokens); only ``key=value`` / ``key: value`` is redacted.
_CREDENTIAL = (
    r"(?:private_?keys?|access_?keys?|api_?keys?|keys?|tokens?|secrets?|passwords?|passwd|pwd"
    r"|credentials?|authorization|auth)"
)
_REDACTIONS = (
    # Any scheme's URL (postgresql://user:pass@host, https://hooks...).
    (re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+"), "<url>"),
    # An Authorization scheme's value.
    (re.compile(r"(?i)\b(?:bearer|basic)\s+\S+"), "<redacted>"),
    # Known token shapes: GitHub, OpenAI-style keys, Slack.
    (
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{8,}"
            r"|xox[abprs]-[\w-]+)"
        ),
        "<redacted>",
    ),
    (
        # An optional closing quote before the separator: dict reprs and JSON
        # ({'api_key': 'x'}, {"password": "x"}).
        re.compile(rf"(?i)\b(?:[A-Za-z0-9]+_)*{_CREDENTIAL}[A-Za-z0-9_]*['\"]?\s*[=:]\s*\S+"),
        "<redacted>",
    ),
    (re.compile(r"\bA(?:KIA|SIA)[A-Z0-9]{16}\b"), "<redacted>"),  # an AWS access key id
    (re.compile(r"(?:~|\.{0,2})?/(?:[\w.@+-]+/)+[\w.@+-]*"), "<path>"),
    # Opaque tokens: long hex, or long base64-like runs with a digit (unit names, which
    # carry hyphens, are not matched).
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "<redacted>"),
    (re.compile(r"\b(?=[A-Za-z0-9+/]*\d)[A-Za-z0-9+/]{32,}={0,2}"), "<redacted>"),
)
_MESSAGE_LIMIT = 300


def _redact(text: Any) -> str | None:
    """Free text from an incident, made safe to serve: URLs, credentials, filesystem paths
    and long opaque tokens are replaced, and the rest is capped."""
    if not isinstance(text, str):
        return None
    out: str = text
    for pattern, mark in _REDACTIONS:
        out = pattern.sub(mark, out)
    return out if len(out) <= _MESSAGE_LIMIT else out[: _MESSAGE_LIMIT - 1] + "…"


def _incident_view(item: dict[str, Any]) -> dict[str, Any]:
    """An incident row through an allowlist: bounded codes as codes, the message redacted,
    and no entity, signature or payload (account ids and URLs travel there)."""
    return {
        "id": item["id"],
        "event_type": _safe_code(item["event_type"]),
        "domain": _safe_code(item["domain"]),
        "severity": _safe_code(item["severity"]),
        "state": _safe_code(item["state"]),
        "first_seen_at": _iso(item["first_seen_at"])
        if isinstance(item["first_seen_at"], datetime)
        else None,
        "last_seen_at": _iso(item["last_seen_at"])
        if isinstance(item["last_seen_at"], datetime)
        else None,
        "occurrence_count": item["occurrence_count"]
        if isinstance(item["occurrence_count"], int)
        else None,
        "closing": item["closing"] is True,
        "message": _redact(item["message"]),
        "probe": _safe_code(item["probe"]),
        "matched_by": _safe_code(item["matched_by"]),
    }


def read_incidents_section() -> dict[str, Any]:
    db = _ops_db()
    if db is None:
        return {"error": "PG unreachable: incidents are not shown"}
    return read_incidents(db)


# ---------------------------------------------------------------- §8 recorders (v4, not v1.1.1)

RECORDER_UNIT = "sibyl-v4-kalshi-book-recorder.service"
CAPTURE_UNIT = "sibyl-v4-forward-capture.service"
CAPTURE_TIMER = "sibyl-v4-forward-capture.timer"
#: Each unit's own exit legend: the recorder's unit file (RestartPreventExitStatus=2 3 4 5 6 7)
#: and its script's "Exit codes:" docstring (the engine's StopForGood classes in
#: ``research/weather_v4/book_recorder.py``, not imported here: it loads pyarrow and
#: cryptography; a test pins these keys to ``STOP_EXIT_CODES`` and each meaning to its class),
#: and the capture script's docstring.
_RECORDER_EXIT = {
    0: "stopped by a signal; final write OK",
    1: "crashed or the final write failed; restarts after 120 s",
    2: "config error (the key); not restarted",
    3: (
        "own venue stop (its own 401/403/429 or WS 9/27): stopped until tau reads the "
        "journal; the crypto capture blocks on it"
    ),
    4: "daily byte cap: down until the ET day rolls",
    5: (
        "peer stop (the peer recorder's stop or the capture's 429 trip file): stopped until "
        "tau reads the journal"
    ),
    6: "partition stop (every series failed its partition check): stopped until tau reads it",
    7: (
        "limit stop (REST suspensions, re-request or reconnect limit, unreadable journals, "
        "roll or relist budget): stopped until tau reads the journal"
    ),
}
_CAPTURE_EXIT = {
    0: "done",
    3: "stopped (non-200, a bad body, STOPPED, a tripwire or a non-IEM URL)",
    4: "network error or run deadline",
    5: "tripwire blind",
    6: "another run holds the lock",
    7: "skipped (NWS timeouts)",
    8: "refused (a venue label its own YES rung contradicts)",
}
#: The recorder's file name (``ParquetSink.write``): ``HHMMSS_<pid>_<n>.parquet``.
_RECORDER_FILE_RE = re.compile(r"(\d{6})_(\d+)_(\d+)\.parquet")
_STOPPED_STAMP_RE = re.compile(r"\d{8}T\d{6}Z")
#: Display only, labelled as such: three missed 5-minute flushes.
RECORDER_STALE = timedelta(minutes=15)
_RECORDER_PROPS = (
    "ActiveState",
    "SubState",
    "Result",
    "NRestarts",
    "ExecMainStatus",
    "MainPID",
    "ExecMainStartTimestamp",
)


def _exit_meaning(props: dict[str, Any], legend: dict[int, str]) -> str:
    """The unit's last run in its own legend; never "clean" for a unit that never ran."""
    if "error" in props:
        return "unread"
    if props.get("LoadState") not in (None, "loaded"):
        return f"not loaded ({props.get('LoadState')})"
    raw = str(props.get("ExecMainStatus", ""))
    status = int(raw) if raw.lstrip("-").isdigit() else None
    pid = props.get("MainPID")
    if props.get("SubState") == "auto-restart":
        last = "unread" if status is None else legend.get(status, f"unknown exit {status}")
        return f"restarting after: {last}"
    if props.get("ActiveState") in ("active", "activating", "reloading", "deactivating"):
        # A run in progress: its ExecMainStatus is not an exit yet.
        return "running" + (f" (pid {pid})" if pid and pid != "0" else "")
    if status is None:
        return "unread"
    if not props.get("ExecMainStartTimestamp"):
        return "never run"
    return legend.get(status, f"unknown exit {status}")


def _read_timer(
    runner: Callable[[list[str], float], Any], ws: ModuleType, timer: str
) -> dict[str, Any]:
    res = runner(
        ["systemctl", "--user", "list-timers", "--all", "-o", "json", timer], CLOCK_TIMEOUT_S
    )
    try:
        entries = json.loads(res.stdout) if res.returncode == 0 else []
    except ValueError:
        entries = []
    entry = next((e for e in entries if isinstance(e, dict) and e.get("unit") == timer), None)
    return {
        "timer": timer,
        "next": _iso(ws._instant_usec(entry.get("next"))) if entry else None,
        "last": _iso(ws._instant_usec(entry.get("last"))) if entry else None,
    }


def _recorder_files(project_root: Path, main_pid: str | None, now: datetime) -> dict[str, Any]:
    """The recorder's newest file and today's count, from the file names it writes: the
    folder is the writer's own ``civil_day(…, INTERNAL_UTC)`` of the batch, and the pid in a
    name says which process wrote it. Never the journal."""
    from sibyl.civil import Basis, civil_day

    base = project_root / "data" / "v4_forward" / "kalshi_book"
    if not base.is_dir():
        return {"error": "the recorder's directory is missing"}
    today = civil_day(now, Basis.INTERNAL_UTC).isoformat()
    days = sorted(p.name for p in base.iterdir() if p.is_dir())

    def files(day: str) -> list[Path]:
        folder = base / day
        if not folder.is_dir():
            return []
        return [p for p in folder.iterdir() if _RECORDER_FILE_RE.fullmatch(p.name)]

    newest = max(
        (f for d in days[-2:] for f in files(d)), key=lambda p: p.stat().st_mtime, default=None
    )
    todays = files(today)
    pids = [m.group(2) for p in todays if (m := _RECORDER_FILE_RE.fullmatch(p.name))]
    running = main_pid if main_pid and main_pid != "0" else None
    age = None if newest is None else max(0.0, now.timestamp() - newest.stat().st_mtime)
    return {
        "today": today,
        "files_today": len(todays),
        "by_running_pid": None if running is None else [pids.count(running), len(todays)],
        "newest_age_s": None if age is None else round(age, 1),
        "stale_after_s": RECORDER_STALE.total_seconds(),
        "stale": None if age is None else age > RECORDER_STALE.total_seconds(),
    }


_READ_CAP = 65_536


def _read_capped(path: Path, *, tail: bool) -> tuple[bytes, bool]:
    """At most ``_READ_CAP`` bytes of a file (its end, for an append-only log), and whether
    it was cut."""
    with path.open("rb") as fh:
        size = fh.seek(0, 2)
        fh.seek(max(0, size - _READ_CAP) if tail else 0)
        return fh.read(_READ_CAP), size > _READ_CAP


def _capture_files(project_root: Path) -> dict[str, Any]:
    """The capture's latch and progress: ``STOPPED`` (append-only ``<stamp> <reason>`` lines:
    only the count and the newest stamp are shown) and ``state.json``'s ``last_end``."""
    base = project_root / "data" / "v4_forward" / "capture"
    if not base.is_dir():
        return {"error": "the capture directory is missing"}
    out: dict[str, Any] = {"stopped": (base / "STOPPED").is_file()}
    if out["stopped"]:
        tail, truncated = _read_capped(base / "STOPPED", tail=True)
        lines = [x for x in tail.decode("utf-8", "replace").splitlines() if x.strip()]
        if truncated and lines:
            lines = lines[1:]  # the first line of a tail may be cut
        stamp = lines[-1].split(" ", 1)[0] if lines else ""
        out["stopped_lines"] = len(lines) if not truncated else None
        out["stopped_last_stamp"] = stamp if _STOPPED_STAMP_RE.fullmatch(stamp) else None
    try:
        head, truncated = _read_capped(base / "state.json", tail=False)
        state = None if truncated else json.loads(head)
    except (OSError, ValueError):
        state = None
    last_end = state.get("last_end") if isinstance(state, dict) else None
    out["last_end"] = last_end if isinstance(last_end, str) and len(last_end) <= 40 else None
    return out


def read_recorders_section(
    project_root: Path, runner: Callable[[list[str], float], Any], now: datetime
) -> dict[str, Any]:
    """§8: the v4 forward recorders, labelled as NOT on the v1.1.1 path: each unit's state
    with its own exit legend, and what its files say. The journal is never parsed."""
    from sibyl.doctor.probes import weather_straddle as ws

    recorder = show_unit(runner, RECORDER_UNIT, _RECORDER_PROPS)
    capture = show_unit(runner, CAPTURE_UNIT, _RECORDER_PROPS)
    return {
        "label": "v4, not on the v1.1.1 path",
        "recorder": {
            "unit": RECORDER_UNIT,
            "state": recorder,
            "last_exit_meaning": _exit_meaning(recorder, _RECORDER_EXIT),
            "files": _recorder_files(project_root, recorder.get("MainPID"), now),
        },
        "capture": {
            "unit": CAPTURE_UNIT,
            "state": capture,
            "last_exit_meaning": _exit_meaning(capture, _CAPTURE_EXIT),
            "timer": _read_timer(runner, ws, CAPTURE_TIMER),
            "files": _capture_files(project_root),
        },
    }


# ---------------------------------------------------------------- §9 after the flip

_FLIP_TIERS = ("shadow_production", "paper_active")
#: The canary's Lane-P dwell after a θ enters paper_active (``single_look_canary``; a test
#: pins the two equal, so this module never imports the canary).
_GRADUATION_DWELL = timedelta(days=7)


class _ReadOnlyDicts:
    """``fetch_one_dict`` over ONE read-only cursor: all ``look1_decisions.read_first``
    reads, so the look-1 store is read in a READ ONLY transaction."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def fetch_one_dict(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        self._cur.execute(sql, params)
        row = self._cur.fetchone()
        if row is None:
            return None
        return dict(zip([d[0] for d in self._cur.description], row, strict=True))


def _layer0(entry: Any, registry: Any, path: Path, now: datetime) -> dict[str, Any]:
    """θ's Layer-0 snapshot or its named hold, as the canary composes it: a shadow θ from
    any round, a paper_active θ from its entry plus the dwell. A hold shows its code only
    (its reason names the state's path)."""
    from sibyl.autopilot.weather_layer0 import weather_layer0_snapshot

    not_before = None
    if entry.status == "paper_active":
        entered = [
            t
            for t in registry.transitions(entry.model_id, int(entry.version))
            if t.to_status == "paper_active"
        ]
        if not entered:
            return {"kind": "hold", "code": "no_entry_record"}
        not_before = datetime.fromisoformat(str(entered[-1].at)) + _GRADUATION_DWELL
    if not path.is_file():
        return {"kind": "hold", "code": "state_missing"}
    got = weather_layer0_snapshot(entry, not_before=not_before, now=now, state_path=path)
    d = got.to_dict()
    if "code" in d:
        return {"kind": "hold", "code": _safe_code(d.get("code"))}
    shadow, _ = _number(d.get("shadow"))
    prod, _ = _number(d.get("prod"))
    return {
        "kind": "snapshot",
        "round_at": d.get("round_at"),
        "digest12": str(d.get("predictor_digest") or "")[:12],
        "n_events": d.get("n_events"),
        "shadow": shadow,
        "prod": prod,
        "beats_parent": d.get("beats_parent") is True,
    }


def _look1(db: Any, entry: Any) -> dict[str, Any]:
    """The FIRST durable look-1 decision for θ's trial key (the store, READ ONLY)."""
    from sibyl.autopilot import look1_decisions as l1
    from sibyl.research.weather_live_gate import WEATHER_LIVE_METRIC_KIND

    if db is None:
        return {"error": "PG unreachable: the look-1 store is not shown"}
    key = l1.decision_key(WEATHER_LIVE_METRIC_KIND, entry.model_id, int(entry.version))
    with _read_only(db) as cur:
        rec = l1.read_first(_ReadOnlyDicts(cur), key)
    if rec is l1.ABSENT:
        return {"state": "absent"}
    if rec is l1.UNREADABLE:
        return {"state": "unreadable"}
    return {
        "state": "recorded",
        "outcome": _safe_code(str(rec.outcome).lower()),
        "reason_code": _safe_code(rec.reason_code),
        "decided_at": None if rec.decided_at is None else str(rec.decided_at),
        "window": [str(rec.window_start), str(rec.window_end)],
        "event_set_sha256": _safe_code(rec.event_set_sha256),
    }


def read_postflip_section(project_root: Path, now: datetime) -> dict[str, Any]:
    """§9: collapsed until a weather family θ is ``shadow_production`` or ``paper_active``
    (a read fault is its own error, never "collapsed"). Each such θ: its Layer-0 snapshot
    or hold and its look-1 record. The on-read live verdict is on the Promotion page, and
    M4 is read with the v1.1.1 scorecard."""
    from sibyl.research import weather_predictor as wp

    registry = _registry(project_root)
    family = wp._in_family(registry.list_all(domain="weather"))
    holders = sorted(
        (e for e in family.values() if getattr(e, "status", None) in _FLIP_TIERS),
        key=lambda e: e.model_id,
    )
    if not holders:
        return {
            "state": "collapsed",
            "reason": "no weather θ is shadow_production or paper_active today",
            "n_family": len(family),
        }
    path = state_path(project_root)
    db = _ops_db()
    rows = []
    for entry in holders:
        digest = (entry.metrics or {}).get("config_hash")
        row: dict[str, Any] = {
            "model_id": entry.model_id,
            "version": entry.version,
            "tier": entry.status,
            "digest12": (digest or "")[:12],
        }
        for key, read in (
            ("layer0", lambda e=entry: _layer0(e, registry, path, now)),
            ("look1", lambda e=entry: _look1(db, e)),
        ):
            try:
                row[key] = read()
            except Exception as exc:  # noqa: BLE001 — one part fails alone
                logger.warning("rsi: post-flip %s unreadable", key, exc_info=True)
                row[key] = {"error": _safe_error(exc)}
        rows.append(row)
    return {
        "state": "open",
        "holders": rows,
        "live_verdict": "on the Promotion page (Layer-1 computed on read)",
        "m4": "read with the v1.1.1 scorecard (§5)",
    }


# ---------------------------------------------------------------- the composite


async def _thread_section(name: str, fn: Callable[..., Any], *args: Any) -> Any:
    """One operational section in a worker thread, behind its own single-flight; its failure
    is that section's ``{error}`` alone."""

    async def load() -> Any:
        try:
            return await asyncio.to_thread(fn, *args)
        except Exception as exc:  # noqa: BLE001 — never error-page the dashboard
            logger.warning("rsi: %s unreadable", name, exc_info=True)
            return {"error": _safe_error(exc)}

    return await _OPS.get_or_load(name, load)


async def build_rsi_weather(project_root: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """The ``/api/portal/rsi/weather`` composite (``{generated_at, provenance, clock, rounds,
    thetas, timeline, frozen}``); each section is its own ``{error}`` on failure."""
    global _LAST_STABLE
    now = now or datetime.now(UTC)
    runner = _clock_runner()
    acq = await _ACQUIRE.get_or_load(
        "acquire", lambda: asyncio.to_thread(acquire, project_root, runner, now)
    )
    out: dict[str, Any] = {"generated_at": now.isoformat(), "clock": acq["clock"], "frozen": False}
    if acq["clock_state"] == "stable":
        try:
            sections = await _GATE_CACHE.get_or_load(
                acq["key"], lambda: _bounded_compute(project_root, acq)
            )
        except ComputeTimeout as exc:
            sections = _error_sections(
                str(exc),
                {"state": acq["ident"], "cache_key": acq["key"], "acquired_at": acq["at"]},
            )
        else:
            if isinstance(sections["rounds"], list):
                with _LAST_STABLE_LOCK:
                    _LAST_STABLE = sections
        flip_clock = acq["clock"]
    else:
        # Fail closed: nothing is computed while the round runs or the clock is unknown.
        with _LAST_STABLE_LOCK:
            snapshot = _LAST_STABLE
        running = acq["clock_state"] == "running"
        out.update(
            frozen=True,
            frozen_reason="the weekly round is running"
            if running
            else "the round clock could not be read",
        )
        sections = snapshot or _error_sections(
            _FROZEN_RUNNING if running else _FROZEN_UNKNOWN, None
        )
        flip_clock = sections.get("clock") or {}

    gate = sections["gate"] or {}
    next_round = None
    if isinstance(flip_clock, dict) and flip_clock.get("next_round"):
        next_round = datetime.fromisoformat(flip_clock["next_round"])
    thetas = sections["thetas"]
    if isinstance(thetas, list):
        thetas = [
            {
                **row,
                "earliest_flip": earliest_flip(row["streak"], row["streak_required"], next_round)
                if row.get("ineligible") is None
                else {"at": None, "status": "not_eligible", "detail": row["ineligible"]},
            }
            for row in thetas
        ]
    out["rounds"] = sections["rounds"]
    out["thetas"] = thetas
    out["books"], out["incidents"], out["recorders"], out["postflip"] = await asyncio.gather(
        _thread_section("books", read_books_section, project_root, runner, now),
        _thread_section("incidents", read_incidents_section),
        _thread_section("recorders", read_recorders_section, project_root, runner, now),
        _thread_section("postflip", read_postflip_section, project_root, now),
    )
    out["timeline"] = sections["timeline"]
    pinned = _pinned_bar_digest()
    out["provenance"] = {
        **sections["provenance"],
        "bar": {
            **gate.get("bar", {}),
            "pinned_digest": pinned,
            "pinned": gate.get("bar", {}).get("digest") == pinned if gate else None,
        },
        "spec": gate.get("spec"),
        "k": gate.get("k"),
        "n_family_digests": gate.get("n_family_digests"),
        "control12": gate.get("control12"),
        "code_sha": _code_sha(),
        "served_at": now.isoformat(),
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
