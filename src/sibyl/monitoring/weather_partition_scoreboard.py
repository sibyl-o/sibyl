"""Versioned CRPS for verified integer-temperature venue partitions.

Interval masses are not cumulative probabilities. Reconstruct a CDF only from a
complete partition under one station/product/date and one forecast snapshot.
NULL-target historical rows have no fallback; final binary outcomes alone do not
identify the realized scalar. Baseline and decision rows are independent cohorts.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

from sibyl.domains.weather.contract_geometry import (
    SEMANTICS_VERSION,
    WeatherTarget,
    verified_realized_value,
)
from sibyl.monitoring.weather_crps import WeatherCrpsResult, compute_weather_crps_scoreboard


def _partition_rows(
    rows: list[tuple[WeatherTarget, dict[str, Any]]],
) -> list[dict[str, Any]] | None:
    by_contract: dict[str, tuple[WeatherTarget, dict[str, Any]]] = {}
    for target, row in rows:
        by_contract.setdefault(target.contract_id, (target, row))
    legs = list(by_contract.values())
    if len(legs) < 2:
        return None
    bases = {
        (t.station, t.product, t.target_date, t.metric, t.units, t.event_ticker) for t, _ in legs
    }
    if len(bases) != 1:
        return None
    legs.sort(key=lambda pair: -math.inf if pair[0].cutpoints[0] is None else pair[0].cutpoints[0])
    if legs[0][0].cutpoints[0] is not None or legs[-1][0].cutpoints[1] is not None:
        return None
    for (left, _), (right, _) in zip(legs, legs[1:]):
        if left.cutpoints[1] is None or left.cutpoints[1] != right.cutpoints[0]:
            return None
    values: set[float] = set()
    probabilities: list[float] = []
    for target, row in legs:
        if row.get("settled_at") is None or row.get("outcome") is None:
            return None
        try:
            y = verified_realized_value(
                target, row["realized_value"], bool(row["outcome"]), row.get("realized_source")
            )
            probability = float(row["predicted_prob"])
            if (
                not math.isfinite(y)
                or not 0 <= probability <= 1
                or target.contains(y) != bool(row["outcome"])
            ):
                return None
        except (TypeError, ValueError, KeyError):
            return None
        values.add(y)
        probabilities.append(probability)
    if len(values) != 1 or not math.isclose(math.fsum(probabilities), 1.0, abs_tol=1e-8):
        return None
    y = next(iter(values))
    # The existing CRPS implementation operates on finite CDF cut points. Its
    # finite-tail approximation stays explicit; no scalar is inferred from bins.
    converted = []
    mass = 0.0
    for (target, row), probability in zip(legs[:-1], probabilities[:-1], strict=True):
        mass += probability
        cutoff = target.cutpoints[1]
        assert cutoff is not None
        converted.append(
            {
                **row,
                "contract_id": f"{target.event_ticker}@cdf:{cutoff:g}",
                "threshold": cutoff,
                "direction": "T",
                "weather_metric": target.metric,
                "predicted_prob": max(0.0, min(1.0, 1.0 - mass)),
                "outcome": y >= cutoff,
                "realized_value": y,
            }
        )
    return converted


def compute_verified_weather_scoreboard(
    rows: list[dict[str, Any]],
    *,
    model_id: str,
    model_version: int,
    domain: str,
    metric: str,
    product: str,
    record_only: bool = False,
    **kwargs: Any,
) -> WeatherCrpsResult:
    """Score one product and row-kind cohort; never pool with ticker-derived history."""
    events: dict[str, dict[Any, list[tuple[WeatherTarget, dict[str, Any]]]]] = {}
    excluded = 0
    for row in rows:
        if bool(row.get("record_only")) != record_only:
            continue
        try:
            target = WeatherTarget.from_snapshot(row.get("weather_target") or {})
        except (TypeError, ValueError):
            excluded += 1
            continue
        if target.metric != metric or target.product != product:
            continue
        if row.get("contract_id") != target.contract_id:
            excluded += 1
            continue
        eid = row.get("scalar_bracket_event_id")
        if not eid or row.get("predicted_at") is None:
            excluded += 1
            continue
        # Baseline producer freezes predicted_at for all legs, including gap-fill.
        # Decision rows without a shared snapshot cannot assert a joint forecast.
        events.setdefault(str(eid), {}).setdefault(row["predicted_at"], []).append((target, row))
    converted: list[dict[str, Any]] = []
    rejected = 0
    for snapshots in events.values():
        accepted = None
        for timestamp in sorted(snapshots):
            accepted = _partition_rows(snapshots[timestamp])
            if accepted is not None:
                break  # earliest complete same-snapshot partition for this event
        if accepted is None:
            rejected += 1
        else:
            converted.extend(accepted)
    result = compute_weather_crps_scoreboard(
        converted,
        model_id=model_id,
        model_version=model_version,
        domain=domain,
        metric=metric,
        **kwargs,
    )
    cohort = f"{metric}@{SEMANTICS_VERSION}:{product}:{'baseline' if record_only else 'decision'}"
    result.health.update(
        {
            "geometry_version": SEMANTICS_VERSION,
            "product": product,
            "record_only": record_only,
            "cohort": cohort,
            "n_unverified_rows": excluded,
            "n_rejected_partitions": rejected,
            "n_fallback_y": 0,
            "baseline_is_strategy_skill": False,
        }
    )
    return replace(result, metric=cohort)
