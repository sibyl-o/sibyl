"""Verified weather YES events and a shared scalar-CDF projection.

Compact Kalshi suffixes identify a market, not its comparator. Discovery supplies
structured strikes and the governing rule; parsing alone never grants eligibility.
The immutable snapshot is persisted with forecasts so later rule/cache changes do
not reinterpret historical predictions. Integer Fahrenheit bins are projected
through half-degree cut points; observed report values are never rounded here.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any

SEMANTICS_VERSION = "kalshi_daily_integer_v1"
PRODUCT = "nws_daily_climate"
# A binding is accepted only when this exact station appears in the venue rule.
# Chicago's venue is Midway, not O'Hare. Unknown stations/products abstain.
_STATIONS = {
    "Chicago Midway, IL": ("CHI", "KMDW", "America/Chicago"),
    "Chicago (CLIMDW)": ("CHI", "KMDW", "America/Chicago"),
    "Central Park, New York": ("NYC", "KNYC", "America/New_York"),
    "New York City (CLINYC)": ("NYC", "KNYC", "America/New_York"),
    "Los Angeles Airport, CA": ("LAX", "KLAX", "America/Los_Angeles"),
    "Los Angeles (CLILAX)": ("LAX", "KLAX", "America/Los_Angeles"),
    "Miami International Airport": ("MIA", "KMIA", "America/New_York"),
    "Miami (CLIMIA)": ("MIA", "KMIA", "America/New_York"),
    "Denver (CLIDEN)": ("DEN", "KDEN", "America/Denver"),
}
_COMPACT = re.compile(r"^KX(?:HIGH|LOW)[A-Z]{2,5}-\d{2}[A-Z]{3}\d{2}-[TB]-?\d+(?:\.\d+)?$", re.I)
_RULE = re.compile(
    r"^If the (highest|lowest) temperature recorded at (.+?) for "
    r"([A-Za-z]+ \d{1,2}, \d{4}), is (.+?)° according to the "
    r"National Weather Service's Climatological Report \(Daily\), "
    r"then the market resolves to Yes\.$"
)

_RULE_NWS_REORDERED = re.compile(
    r"^If the (highest|lowest) temperature recorded (?:at|in) (.+?) for "
    r"([A-Za-z]+ \d{1,2}, \d{4}) as reported by the "
    r"National Weather Service's Climatological Report \(Daily\), is (.+?)°, "
    r"then the market resolves to Yes\.$"
)
_RULE_TWC = re.compile(
    r"^If the (maximum|minimum) temperature recorded at (.+?) for "
    r"([A-Za-z]+ \d{1,2}, \d{4}), is (.+?)° fahrenheit according to "
    r"The Weather Company, then the market resolves to Yes\.$"
)


def requires_verified_target(contract_id: str) -> bool:
    return isinstance(contract_id, str) and bool(_COMPACT.fullmatch(contract_id))


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _integer(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("strike must be numeric")
    value = float(value)
    if not math.isfinite(value) or not value.is_integer():
        raise ValueError("daily climate strike must be a finite integer Fahrenheit value")
    return float(value)


@dataclass(frozen=True)
class WeatherTarget:
    """Decision-time venue rule snapshot; all bounds are reported Fahrenheit."""

    contract_id: str
    event_ticker: str
    city: str
    metric: str
    target_date: str
    station: str
    timezone: str
    product: str
    units: str
    strike_type: str
    floor_strike: float | None
    cap_strike: float | None
    rule_hash: str
    source: str
    retrieved_at: str
    version: str = SEMANTICS_VERSION

    @property
    def measurement_cohort(self) -> str:
        return f"{self.metric}@{self.version}:{self.product}"

    @property
    def target_id(self) -> str:
        fields = asdict(self)
        fields.pop("retrieved_at")
        fields.pop("source")
        return _digest(fields)

    @property
    def cutpoints(self) -> tuple[float | None, float | None]:
        if self.strike_type == "between":
            assert self.floor_strike is not None and self.cap_strike is not None
            return self.floor_strike - 0.5, self.cap_strike + 0.5
        if self.strike_type == "greater":
            assert self.floor_strike is not None
            return self.floor_strike + 0.5, None
        assert self.cap_strike is not None
        return None, self.cap_strike - 0.5

    def contains(self, value: float) -> bool:
        if not math.isfinite(value) or not float(value).is_integer():
            raise ValueError("observed value is not on the declared integer Fahrenheit grid")
        if self.strike_type == "greater":
            return value > self.floor_strike  # type: ignore[operator]
        if self.strike_type == "less":
            return value < self.cap_strike  # type: ignore[operator]
        return self.floor_strike <= value <= self.cap_strike  # type: ignore[operator]

    def probability(self, cdf: Callable[[float], float]) -> float:
        lower, upper = self.cutpoints
        lo = 0.0 if lower is None else float(cdf(lower))
        hi = 1.0 if upper is None else float(cdf(upper))
        if not (0 <= lo <= hi <= 1):
            raise ValueError("invalid or non-monotone endpoint CDF")
        return hi - lo

    def normal_probability(self, mean: float, sigma: float) -> float:
        if not math.isfinite(mean) or not math.isfinite(sigma) or sigma <= 0:
            raise ValueError("invalid forecast distribution")
        return self.probability(lambda t: 0.5 * math.erfc(-(t - mean) / sigma / math.sqrt(2)))

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "target_id": self.target_id}

    @classmethod
    def from_snapshot(cls, snapshot: Mapping[str, Any]) -> WeatherTarget:
        fields = dict(snapshot)
        identity = fields.pop("target_id", None)
        try:
            target = cls(**fields)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid weather target snapshot") from exc
        if target.version != SEMANTICS_VERSION or target.target_id != identity:
            raise ValueError("unknown or corrupted weather target snapshot")
        if target.strike_type not in {"less", "greater", "between"}:
            raise ValueError("unsupported weather target")
        return target

    @classmethod
    def from_market(
        cls, market: Mapping[str, Any], *, source: str = "", retrieved_at: str = ""
    ) -> WeatherTarget:
        from sibyl.domains.weather.city_codes import normalize_city
        from sibyl.domains.weather.parser import WeatherContractParser

        cid = str(market.get("ticker") or "")
        if not requires_verified_target(cid):
            raise ValueError("not a compact Kalshi daily temperature contract")
        meta = WeatherContractParser().parse(cid)
        if meta is None:
            raise ValueError("invalid weather ticker")
        event = str(market.get("event_ticker") or "")
        if event != "-".join(cid.split("-", 2)[:2]):
            raise ValueError("event identity conflicts with ticker")
        rule = str(market.get("rules_primary") or "")
        parsed = _RULE.fullmatch(rule) or _RULE_NWS_REORDERED.fullmatch(rule)
        product = PRODUCT
        if parsed is None:
            parsed = _RULE_TWC.fullmatch(rule)
            product = "weather_company_daily"
        if parsed is None:
            raise ValueError("unrecognized station/date/product/comparator rule")
        extreme, station_name, date_text, comparison = parsed.groups()
        binding = _STATIONS.get(station_name)
        if binding is None or binding[0] != normalize_city(meta.extra.get("city")):
            raise ValueError("unverified or conflicting settlement station")
        try:
            day = datetime.strptime(date_text, "%B %d, %Y")
        except ValueError:
            day = datetime.strptime(date_text, "%b %d, %Y")
        # The venue rule names a civil day in the station calendar (binding[2]),
        # not an instant. Preserve its calendar components; no UTC/ET conversion.
        target_date = date(day.year, day.month, day.day).isoformat()
        metric = "daily_high" if extreme in {"highest", "maximum"} else "daily_low"
        if target_date != meta.extra["target_date"] or metric != meta.contract_type:
            raise ValueError("rule date or metric conflicts with ticker")
        kind = str(market.get("strike_type") or "")
        floor = market.get("floor_strike")
        cap = market.get("cap_strike")
        floor = None if floor is None else _integer(floor)
        cap = None if cap is None else _integer(cap)
        if kind == "between" and floor is not None and cap is not None and floor <= cap:
            expected = f"between {floor:g}-{cap:g}"
        elif kind == "greater" and floor is not None and cap is None:
            expected = f"greater than {floor:g}"
        elif kind == "less" and cap is not None and floor is None:
            expected = f"less than {cap:g}"
        else:
            raise ValueError("invalid strike geometry")
        if comparison != expected:
            raise ValueError("structured strikes conflict with governing rule")
        return cls(
            contract_id=cid,
            event_ticker=event,
            city=binding[0],
            metric=metric,
            target_date=target_date,
            station=binding[1],
            timezone=binding[2],
            product=product,
            units="F_integer",
            strike_type=kind,
            floor_strike=floor,
            cap_strike=cap,
            rule_hash=_digest([rule, market.get("rules_secondary") or ""]),
            source=source or f"https://api.elections.kalshi.com/trade-api/v2/markets/{cid}",
            retrieved_at=retrieved_at or datetime.now(UTC).isoformat(),
        )


_targets: dict[str, WeatherTarget] = {}
_blocked: set[str] = set()
_lock = threading.RLock()


def register_market(market: Mapping[str, Any], **kwargs: str) -> WeatherTarget | None:
    """Install verified metadata, refusing replacement of a different rule snapshot."""
    cid = str(market.get("ticker") or "")
    with _lock:
        try:
            target = WeatherTarget.from_market(market, **kwargs)
        except (TypeError, ValueError):
            _blocked.add(cid)
            return None
        previous = _targets.get(cid)
        if previous is not None and previous.target_id != target.target_id:
            _blocked.add(cid)
            return None
        _targets[cid] = previous or target
        _blocked.discard(cid)
        return _targets[cid]


def get_target(contract_id: str) -> WeatherTarget | None:
    with _lock:
        return None if contract_id in _blocked else _targets.get(contract_id)


def clear_targets() -> None:
    """Reset process metadata (primarily for isolated tests)."""
    with _lock:
        _targets.clear()
        _blocked.clear()


def unsupported_weather_venue(contract_id: str) -> bool:
    """ForecastEx requires native rule/instrument binding; Kalshi aliases do not provide it."""
    return contract_id.upper().startswith(("FX-", "FORECASTEX-"))


def independent_strategy_eligible(metadata: Any, contract_id: str) -> bool:
    """Independent compact repricers have no admitted forecast composition yet."""
    return eligible(metadata, contract_id) and not requires_verified_target(contract_id)


def prediction_is_admitted(prediction: Any) -> bool:
    """A missing, malformed or refused model result cannot authorize a signal."""
    if not isinstance(prediction, dict):
        return False
    try:
        probability = float(prediction["probability"])
        confidence = float(prediction["confidence"])
        return (
            math.isfinite(probability)
            and 0 <= probability <= 1
            and math.isfinite(confidence)
            and 0 < confidence <= 1
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def eligible(metadata: Any, contract_id: str | None = None) -> bool:
    cid = contract_id if contract_id is not None else metadata.raw_id
    return not unsupported_weather_venue(cid) and (
        not requires_verified_target(cid) or get_target(cid) is not None
    )


def probability_from_canonical(metadata: Any, ladder: Mapping[float, float]) -> float | None:
    """Project metric-natural model endpoint probabilities into this contract's YES."""
    target = get_target(metadata.raw_id)
    if requires_verified_target(metadata.raw_id):
        if target is None:
            return None
        try:
            return target.probability(
                lambda t: 1 - ladder[t] if target.metric == "daily_high" else ladder[t]
            )
        except (KeyError, ValueError):
            return None
    value = ladder.get(float(metadata.extra["threshold"]))
    if value is None:
        return None
    natural = "T" if metadata.contract_type == "daily_high" else "B"
    direction = str(metadata.extra.get("direction") or natural).upper()
    if direction not in {"T", "B"}:
        direction = natural
    return 1 - value if direction != natural else value


def normal_probability(metadata: Any, mean: float, sigma: float) -> float | None:
    target = get_target(metadata.raw_id)
    if requires_verified_target(metadata.raw_id):
        return None if target is None else target.normal_probability(mean, sigma)
    threshold = float(metadata.extra["threshold"])
    cdf = 0.5 * math.erfc(-(threshold - mean) / sigma / math.sqrt(2))
    natural = "T" if metadata.contract_type == "daily_high" else "B"
    direction = str(metadata.extra.get("direction") or natural).upper()
    return cdf if direction == "B" else 1 - cdf


def verified_realized_value(target: WeatherTarget, value: Any, outcome: bool, proof: Any) -> float:
    """Validate scalar truth against a frozen target without consulting current rules."""
    if not isinstance(proof, dict):
        raise ValueError("missing scalar provenance")
    required = {
        "kind": "kalshi_final_expiration_value",
        "target_id": target.target_id,
        "station": target.station,
        "product": target.product,
        "target_date": target.target_date,
        "units": target.units,
    }
    if any(proof.get(k) != v for k, v in required.items()):
        raise ValueError("scalar provenance conflicts with prediction target")
    if not isinstance(proof.get("source"), str) or not proof["source"].startswith("https://"):
        raise ValueError("missing scalar source URL")
    retrieved = datetime.fromisoformat(proof.get("retrieved_at") or "")
    if retrieved.tzinfo is None or isinstance(value, bool):
        raise ValueError("invalid scalar observation")
    scalar = float(value)
    if target.contains(scalar) != outcome:
        raise ValueError("scalar outcome disagrees with target")
    return scalar
