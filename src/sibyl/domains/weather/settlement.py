"""Authoritative compact Kalshi weather resolution, separate from METAR features."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from sibyl.domains.weather.contract_geometry import WeatherTarget

logger = logging.getLogger(__name__)
_BASE = "https://api.elections.kalshi.com/trade-api/v2"


@dataclass
class WeatherResolutions:
    """Binary outcomes can be known while continuous scoring truth is unavailable."""

    items: list[tuple[str, bool, float | None]] = field(default_factory=list)
    pending: set[str] = field(default_factory=set)
    provenance: dict[str, dict[str, Any]] = field(default_factory=dict)


def fetch_market_snapshots(contract_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Read public market snapshots, grouping sibling contracts into one request.

    Aged markets move to the historical endpoint. Missing markets and request
    failures remain absent (pending to the caller), never become NO outcomes.
    """
    result: dict[str, dict[str, Any]] = {}
    events = {"-".join(cid.split("-", 2)[:2]) for cid in contract_ids}
    with httpx.Client(timeout=15.0) as client:
        for event in sorted(events):
            wanted = {cid for cid in contract_ids if "-".join(cid.split("-", 2)[:2]) == event}
            for route in ("markets", "historical/markets"):
                try:
                    cursor = ""
                    while True:
                        params: dict[str, Any] = {"event_ticker": event, "limit": 100}
                        if cursor:
                            params["cursor"] = cursor
                        response = client.get(f"{_BASE}/{route}", params=params)
                        response.raise_for_status()
                        body = response.json()
                        for market in body.get("markets", []):
                            cid = market.get("ticker")
                            if cid in wanted:
                                result[cid] = {
                                    **market,
                                    "_source_url": str(response.url),
                                    "_retrieved_at": datetime.now(UTC).isoformat(),
                                }
                        next_cursor = str(body.get("cursor") or "")
                        if not next_cursor or next_cursor == cursor:
                            break
                        cursor = next_cursor
                    if wanted <= result.keys():
                        break
                except (httpx.HTTPError, ValueError, TypeError):
                    logger.warning(
                        "weather venue snapshot unavailable for %s (%s)",
                        event,
                        route,
                        exc_info=True,
                    )
    return result


def resolve_markets(
    contract_ids: set[str],
    fetcher: Callable[[set[str]], dict[str, dict[str, Any]]] = fetch_market_snapshots,
) -> WeatherResolutions:
    """Use final venue results for money and separately validate scalar evidence."""
    resolved = WeatherResolutions(pending=set(contract_ids))
    if not contract_ids:
        return resolved
    try:
        markets = fetcher(contract_ids)
    except Exception:
        logger.warning(
            "weather venue resolution fetch failed; retaining pending contracts", exc_info=True
        )
        return resolved
    for cid in sorted(contract_ids):
        market = markets.get(cid)
        if not isinstance(market, dict) or market.get("ticker") != cid:
            continue
        outcome_text = market.get("result")
        if market.get("status") not in {"finalized", "settled"} or outcome_text not in {
            "yes",
            "no",
        }:
            continue
        outcome = outcome_text == "yes"
        target: WeatherTarget | None = None
        source = None
        value = None
        try:
            target = WeatherTarget.from_market(
                market,
                source=str(market.get("_source_url") or f"{_BASE}/markets/{cid}"),
                retrieved_at=str(market.get("_retrieved_at") or datetime.now(UTC).isoformat()),
            )
            raw_value = market.get("expiration_value")
            if raw_value is None or isinstance(raw_value, bool):
                raise ValueError("boolean expiration value")
            scalar = float(raw_value)
            if not math.isfinite(scalar) or target.contains(scalar) != outcome:
                raise ValueError("expiration scalar disagrees with final result")
            value = scalar
            source = {
                "kind": "kalshi_final_expiration_value",
                "source": target.source,
                "retrieved_at": target.retrieved_at,
                "target_id": target.target_id,
                "station": target.station,
                "target_date": target.target_date,
                "product": target.product,
                "units": target.units,
            }
        except (ValueError, TypeError):
            logger.info("weather binary result known without verified scalar: %s", cid)
        resolved.items.append((cid, outcome, value))
        resolved.pending.discard(cid)
        resolved.provenance[cid] = {
            "weather_target": None if target is None else target.to_dict(),
            "realized_source": source,
        }
    return resolved
