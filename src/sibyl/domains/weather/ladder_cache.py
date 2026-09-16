"""Per-cycle registry of a weather event's full strike ladder (W-c batch seam).

The weather prediction model's per-contract predict path computes each strike
INDEPENDENTLY, so per-strike XGBoost jitter can make an event's exceedance
ladder non-monotone — which the CRPS scoreboard rejects (the whole event is
dropped). The tested ``WeatherPredictionModel.enforce_monotonicity`` PAVA fixes
this but had no "batch seam" where all thresholds of one event are visible
together.

This module is that seam — the weather analog of crypto's process-global
``_SCANNED_MARKETS`` (PR #1352). The live trader registers every weather
event's full threshold list from the cycle's contract set BEFORE the predict
loop; the model reads it at predict time to build ONE coherent (PAVA'd) ladder
per event and serve every sibling contract from it. Populating EAGERLY from the
known contract set (not lazily on first-contact) means the ladder is complete
the first time any strike is scored — no partial-ladder race.

Process-global + cleared each cycle: a weather event's strike list is stable
within a cycle, and staleness across cycles is bounded by ``clear()`` at cycle
start. Fail-soft: a missing entry just means the model falls back to its
per-contract (possibly non-coherent) prediction, exactly as before this seam.

Single-LiveTrader-per-process assumption (same as crypto's ``_SCANNED_MARKETS``):
each paper book runs in its OWN process (its own systemd service), so this
module global is never shared between two concurrent LiveTraders — the
clear-then-rebuild each cycle can't race another book's registration.

``generation()`` increments on every ``clear()`` (hence every cycle rebuild).
The model folds it into its per-event ladder-memo key so a new cycle ALWAYS
rebuilds the coherent ladder from that cycle's freshly-registered strikes +
current forecast — never serving a stale ladder across cycles even though a
weather event's ``corrected_temp`` snapshot is stable across cycles within a
forecast window (unlike crypto's per-cycle-moving spot).
"""

from __future__ import annotations

import threading

# (city_canonical, target_date_iso, contract_type) -> sorted distinct thresholds.
# contract_type distinguishes the daily_high vs daily_low ladders (separate
# Kalshi series, separate exceedance ladders — never mixed in one event).
_LADDER: dict[tuple[str, str, str], list[float]] = {}
_GENERATION = 0
_LOCK = threading.Lock()

# The metrics that have a threshold ladder worth coherence-enforcing. Precip /
# snowfall / wind are single-sided or sparse; only the temperature ladders
# exhibit the multi-strike monotonicity the CRPS gate checks.
LADDER_METRICS = frozenset({"daily_high", "daily_low"})


def _key(city: str, target_date: str, contract_type: str) -> tuple[str, str, str]:
    from sibyl.domains.weather.city_codes import normalize_city

    return (normalize_city(city) or city.upper(), str(target_date), str(contract_type))


def register(city: str, target_date: str, contract_type: str, thresholds: list[float]) -> None:
    """Register (or extend) one event's threshold ladder for this cycle.

    Idempotent within a cycle: repeated registration MERGES thresholds (union,
    sorted, deduped) so a caller that streams strikes in batches still ends with
    the complete ladder. No-op for non-ladder metrics.
    """
    global _GENERATION
    if contract_type not in LADDER_METRICS or not thresholds:
        return
    k = _key(city, target_date, contract_type)
    with _LOCK:
        existing = _LADDER.get(k)
        merged = set(existing) if existing else set()
        for t in thresholds:
            try:
                merged.add(float(t))
            except (TypeError, ValueError):
                continue
        if merged and sorted(merged) != existing:
            _LADDER[k] = sorted(merged)
            _GENERATION += 1


def get(city: str, target_date: str, contract_type: str) -> list[float] | None:
    """Return the event's sorted distinct thresholds, or None if unregistered."""
    with _LOCK:
        v = _LADDER.get(_key(city, target_date, contract_type))
        return list(v) if v is not None else None


def clear() -> None:
    """Drop all registered ladders + bump the generation (new cycle boundary)."""
    global _GENERATION
    with _LOCK:
        _LADDER.clear()
        _GENERATION += 1


def generation() -> int:
    """Monotone cycle counter — increments on every ``clear()``.

    Folded into the model's ladder-memo key so a new cycle rebuilds the
    coherent ladder rather than reading a stale cross-cycle memo entry.
    """
    with _LOCK:
        return _GENERATION


def size() -> int:
    """Number of registered event ladders (observability/tests)."""
    with _LOCK:
        return len(_LADDER)


def build_from_contracts(contract_ids: list[str]) -> int:
    """Clear + repopulate the registry from a cycle's FULL contract set.

    Parses each weather contract id, groups by (city, target_date,
    contract_type), and registers every event's complete threshold set — so
    when the predict loop reaches the FIRST strike of an event, the whole
    ladder is already known (no lazy partial-ladder race). Non-weather /
    unparseable / non-ladder ids are skipped. Returns the number of event
    ladders registered. Call ONCE per cycle before the predict loop; it clears
    the previous cycle's ladders itself.
    """
    from sibyl.domains.weather.parser import WeatherContractParser

    parser = WeatherContractParser()
    groups: dict[tuple[str, str, str], set[float]] = {}
    for cid in contract_ids:
        try:
            meta = parser.parse(cid)
        except Exception:
            continue
        if meta is None:
            continue
        ctype = meta.contract_type
        if ctype not in LADDER_METRICS:
            continue
        city = meta.extra.get("city")
        target_date = meta.extra.get("target_date")
        thr = meta.extra.get("threshold")
        if not city or not target_date or thr is None:
            continue
        try:
            from sibyl.domains.weather.contract_geometry import get_target, requires_verified_target

            if requires_verified_target(cid):
                target = get_target(cid)
                if target is None:
                    continue
                points = [t for t in target.cutpoints if t is not None]
            else:
                points = [float(thr)]
            groups.setdefault((str(city), str(target_date), ctype), set()).update(points)
        except (TypeError, ValueError):
            continue

    global _GENERATION
    with _LOCK:
        _LADDER.clear()
        _LADDER.update({_key(*key): sorted(thrs) for key, thrs in groups.items()})
        _GENERATION += 1
    return len(groups)
