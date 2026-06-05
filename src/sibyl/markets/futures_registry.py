"""Source-of-truth registry for futures contract families and contract-month resolution.

Loads ``configs/futures_specs.json`` once at startup and exposes lookups for:

* per-family static spec (multiplier, tick size, point value, exchange, etc.)
* given a root symbol and a reference date, the front-month
  ``FutureInstrument`` (and optionally back-month for roll planning)
* expiry / first-notice-day computation per the rules encoded in the spec

The expiry rule strings in the JSON config (``third_friday``,
``last_business_day_of_month``, etc.) map to a small dispatcher in this
module rather than being eval'd. Adding a new rule means adding a Python
function plus a JSON entry — no code generation, no plugin loaders.

Continuous-contract construction (back-adjusted, ratio-adjusted,
unadjusted) lands in ``markets/continuous_series.py`` (Phase 1) and
consumes this registry's contract resolution.
"""

from __future__ import annotations

import calendar
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sibyl.markets.instruments import (
    Currency,
    Exchange,
    FutureInstrument,
    SettlementType,
    TradingHours,
)

# ---------------------------------------------------------------------------
# CME month codes
# ---------------------------------------------------------------------------


MONTH_CODE_TO_MONTH: dict[str, int] = {
    "F": 1,  # January
    "G": 2,  # February
    "H": 3,  # March
    "J": 4,  # April
    "K": 5,  # May
    "M": 6,  # June
    "N": 7,  # July
    "Q": 8,  # August
    "U": 9,  # September
    "V": 10,  # October
    "X": 11,  # November
    "Z": 12,  # December
}

MONTH_TO_CODE: dict[int, str] = {v: k for k, v in MONTH_CODE_TO_MONTH.items()}


# ---------------------------------------------------------------------------
# Family spec (static, per-family)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FuturesFamilySpec:
    """Static spec for a futures family (ES, NQ, ZN, ...) loaded from JSON."""

    root: str
    name: str
    underlying: str
    exchange: Exchange
    multiplier_cents: int
    tick_size_cents: int
    point_value_cents: int
    settlement_type: SettlementType
    contract_months: tuple[str, ...]  # ordered: e.g. ("H","M","U","Z")
    fnd_offset_days: int
    last_trading_day_rule: str
    quote_currency: Currency = Currency.USD
    margin_currency: Currency = Currency.USD
    # False when the family's price scale can't represent notional reliably
    # (e.g. 6J: JPY/USD ~0.0067 collapses under the builder's round(close*100)).
    notional_supported: bool = True
    trading_hours: TradingHours | None = None

    def __post_init__(self) -> None:
        for code in self.contract_months:
            if code not in MONTH_CODE_TO_MONTH:
                raise ValueError(
                    f"Family {self.root}: invalid contract month code {code!r}; "
                    f"must be one of {list(MONTH_CODE_TO_MONTH)}"
                )


# ---------------------------------------------------------------------------
# Expiry / FND rules
# ---------------------------------------------------------------------------


def _third_friday(year: int, month: int) -> date:
    """Third Friday of the month — ES, NQ, RTY, MES, MNQ, M2K, FX cycles."""
    first = date(year, month, 1)
    weekday = first.weekday()  # Mon=0, Fri=4
    days_to_first_friday = (4 - weekday) % 7
    return first + timedelta(days=days_to_first_friday + 14)


def _last_business_day_of_month(year: int, month: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    d = date(year, month, last_day)
    while d.weekday() >= 5:  # Sat / Sun
        d -= timedelta(days=1)
    return d


def _seven_business_days_before_eom(year: int, month: int) -> date:
    """Treasuries: last trading day = 7 business days before end of month."""
    eom = _last_business_day_of_month(year, month)
    business_days_back = 0
    d = eom
    while business_days_back < 7:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            business_days_back += 1
    return d


def _third_last_business_day_of_month(year: int, month: int) -> date:
    """Gold / silver / copper expiry rule (COMEX metals)."""
    eom = _last_business_day_of_month(year, month)
    business_days_back = 0
    d = eom
    while business_days_back < 2:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            business_days_back += 1
    return d


def _third_business_day_before_25th(year: int, month: int) -> date:
    """WTI Crude (CL) rule: 3 business days before the 25th of the month
    *prior* to the contract month."""
    prior_month = month - 1 if month > 1 else 12
    prior_year = year if month > 1 else year - 1
    target = date(prior_year, prior_month, 25)
    business_days_back = 0
    d = target
    while business_days_back < 3:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            business_days_back += 1
    return d


def _three_business_days_before_first_of_month(year: int, month: int) -> date:
    """Henry Hub Nat Gas (NG): 3 business days before first of contract month."""
    target = date(year, month, 1)
    business_days_back = 0
    d = target
    while business_days_back < 3:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            business_days_back += 1
    return d


def _second_business_day_before_third_wed(year: int, month: int) -> date:
    """CME FX rule: second business day before the third Wednesday."""
    first = date(year, month, 1)
    weekday = first.weekday()  # Wed=2
    days_to_first_wed = (2 - weekday) % 7
    third_wed = first + timedelta(days=days_to_first_wed + 14)
    business_days_back = 0
    d = third_wed
    while business_days_back < 2:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            business_days_back += 1
    return d


def _wednesday_before_third_friday_30d_out(year: int, month: int) -> date:
    """VIX rule: Wednesday 30 days before the third Friday of the *next* month
    (the SPX option expiry the VIX is calculated from)."""
    next_month = month + 1 if month < 12 else 1
    next_year = year if month < 12 else year + 1
    target_friday = _third_friday(next_year, next_month)
    return target_friday - timedelta(days=30)


def _business_day_before_15th(year: int, month: int) -> date:
    """Grains rule (ZC, ZW, ZS, ZL, ZM): business day prior to the 15th of the
    contract month. CBOT uses this for all the grain complex contracts."""
    target = date(year, month, 15)
    d = target - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _last_business_day_of_prior_month(year: int, month: int) -> date:
    """NYMEX refined products (HO, RB): last business day of the month *prior*
    to the contract month. Same calendar pattern as natural gas but the
    NG-specific rule (`three_business_days_before_first_of_month`) doesn't
    line up exactly — HO/RB settle one business day later."""
    prior_month = month - 1 if month > 1 else 12
    prior_year = year if month > 1 else year - 1
    return _last_business_day_of_month(prior_year, prior_month)


_EXPIRY_RULES = {
    "third_friday": _third_friday,
    "last_business_day_of_month": _last_business_day_of_month,
    "seven_business_days_before_eom": _seven_business_days_before_eom,
    "third_last_business_day_of_month": _third_last_business_day_of_month,
    "third_business_day_before_25th": _third_business_day_before_25th,
    "three_business_days_before_first_of_month": _three_business_days_before_first_of_month,
    "second_business_day_before_third_wed": _second_business_day_before_third_wed,
    "wednesday_before_third_friday_30d_out": _wednesday_before_third_friday_30d_out,
    "business_day_before_15th": _business_day_before_15th,
    "last_business_day_of_prior_month": _last_business_day_of_prior_month,
}


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@dataclass
class FuturesContractRegistry:
    """Loads ``configs/futures_specs.json`` and exposes contract resolution."""

    specs_path: Path = field(
        default_factory=lambda: (
            Path(__file__).resolve().parents[3] / "configs" / "futures_specs.json"
        )
    )
    _families: dict[str, FuturesFamilySpec] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self._load()

    def _load(self) -> None:
        if not self.specs_path.exists():
            raise FileNotFoundError(f"Futures specs not found at {self.specs_path}")
        raw = json.loads(self.specs_path.read_text())
        families = raw.get("families", {})
        for root, body in families.items():
            self._families[root] = self._family_from_dict(root, body)

    @staticmethod
    def _family_from_dict(root: str, body: dict[str, Any]) -> FuturesFamilySpec:
        rule = body["last_trading_day_rule"]
        if rule not in _EXPIRY_RULES:
            raise ValueError(
                f"Family {root}: unknown last_trading_day_rule {rule!r}; "
                f"must be one of {list(_EXPIRY_RULES)}"
            )
        hours_raw = body.get("trading_hours")
        hours = (
            TradingHours(
                rth_open_minutes_utc=int(hours_raw["rth_open_minutes_utc"]),
                rth_close_minutes_utc=int(hours_raw["rth_close_minutes_utc"]),
                eth_open_minutes_utc=int(hours_raw["eth_open_minutes_utc"]),
                eth_close_minutes_utc=int(hours_raw["eth_close_minutes_utc"]),
                has_overnight=bool(hours_raw.get("has_overnight", True)),
                daily_settle_minutes_utc=int(hours_raw.get("daily_settle_minutes_utc", 1260)),
            )
            if hours_raw
            else None
        )
        return FuturesFamilySpec(
            root=root,
            name=body["name"],
            underlying=body["underlying"],
            exchange=Exchange(body["exchange"]),
            multiplier_cents=int(body["multiplier_cents"]),
            tick_size_cents=int(body["tick_size_cents"]),
            point_value_cents=int(body["point_value_cents"]),
            settlement_type=SettlementType(body["settlement_type"]),
            contract_months=tuple(body["contract_months"]),
            fnd_offset_days=int(body["fnd_offset_days"]),
            last_trading_day_rule=rule,
            quote_currency=Currency(body.get("quote_currency", "USD")),
            margin_currency=Currency(body.get("margin_currency", "USD")),
            notional_supported=bool(body.get("notional_supported", True)),
            trading_hours=hours,
        )

    # -- public API -------------------------------------------------------

    def family(self, root: str) -> FuturesFamilySpec:
        if root not in self._families:
            raise KeyError(
                f"Unknown futures family {root!r}; registered families: {sorted(self._families)}"
            )
        return self._families[root]

    def has_family(self, root: str) -> bool:
        """True if ``root`` is a registered futures family (e.g. ``"MES"``).

        A cheap membership test for callers that only need to know whether a
        symbol belongs to the futures domain (e.g. the ledger-domain resolver)
        without the KeyError-raising :meth:`family` lookup.
        """
        return root in self._families

    def all_roots(self) -> list[str]:
        return sorted(self._families.keys())

    def notional_cents(self, root: str, price_cents: int, quantity: int = 1) -> int | None:
        """Contract dollar-delta notional in cents = price_cents * multiplier_cents * qty.

        Single source of truth for futures notional. The system previously had
        none — ``price * qty`` everywhere ignored the contract multiplier, so a
        1-lot ES read as ~$5k instead of ~$250k. Returns ``None`` when the
        family's price scale can't represent notional reliably
        (``notional_supported`` is False; see 6J).
        """
        fam = self.family(root)
        if not fam.notional_supported:
            return None
        return int(price_cents) * int(fam.multiplier_cents) * int(quantity)

    def expiry_for(self, root: str, year: int, month_code: str) -> date:
        """Compute last-trading-day for a specific contract."""
        fam = self.family(root)
        if month_code not in fam.contract_months:
            raise ValueError(
                f"Family {root}: month code {month_code!r} not in active cycle "
                f"{fam.contract_months}"
            )
        month = MONTH_CODE_TO_MONTH[month_code]
        return _EXPIRY_RULES[fam.last_trading_day_rule](year, month)

    def first_notice_for(self, root: str, year: int, month_code: str) -> date | None:
        """Compute first-notice-day for physical-delivery contracts only."""
        fam = self.family(root)
        if fam.settlement_type != SettlementType.PHYSICAL:
            return None
        expiry = self.expiry_for(root, year, month_code)
        return expiry + timedelta(days=fam.fnd_offset_days)

    def resolve(self, root: str, year: int, month_code: str) -> FutureInstrument:
        """Return a fully-specified ``FutureInstrument`` for one contract."""
        fam = self.family(root)
        expiry = self.expiry_for(root, year, month_code)
        fnd = self.first_notice_for(root, year, month_code)
        contract_year_two_digit = year % 100
        return FutureInstrument(
            root=root,
            contract_month=f"{month_code}{contract_year_two_digit:02d}",
            underlying=fam.underlying,
            exchange=fam.exchange,
            expiry_date=expiry,
            multiplier_cents=fam.multiplier_cents,
            tick_size_cents=fam.tick_size_cents,
            point_value_cents=fam.point_value_cents,
            first_notice_day=fnd,
            last_trading_day=expiry,
            contract_size=1,
            settlement_type=fam.settlement_type,
            quote_currency=fam.quote_currency,
            margin_currency=fam.margin_currency,
            trading_hours=fam.trading_hours,
        )

    def front_month(self, root: str, as_of: date) -> FutureInstrument:
        """Find the closest contract whose last-trading-day is on or after
        ``as_of``. Searches forward through the family's month cycle.
        """
        fam = self.family(root)
        # Search up to 3 years forward — covers any cycle including quarterlies
        # and gives a buffer for thin-month contracts that have already expired
        # at the start of the search.
        candidates: list[tuple[date, str, int]] = []
        for year_offset in range(0, 4):
            for code in fam.contract_months:
                y = as_of.year + year_offset
                expiry = self.expiry_for(root, y, code)
                if expiry >= as_of:
                    candidates.append((expiry, code, y))
        if not candidates:
            raise RuntimeError(f"No active {root} contract found within 4 years of {as_of}")
        candidates.sort()
        first_expiry, code, year = candidates[0]
        return self.resolve(root, year, code)

    def back_month(self, root: str, as_of: date, n: int = 1) -> FutureInstrument:
        """Return the n-th contract beyond the front month (n=1 -> next contract)."""
        fam = self.family(root)
        candidates: list[tuple[date, str, int]] = []
        for year_offset in range(0, 4):
            for code in fam.contract_months:
                y = as_of.year + year_offset
                expiry = self.expiry_for(root, y, code)
                if expiry >= as_of:
                    candidates.append((expiry, code, y))
        candidates.sort()
        if len(candidates) <= n:
            raise RuntimeError(
                f"Only {len(candidates)} active {root} contracts within 4 years of {as_of}; "
                f"requested back month n={n}"
            )
        _, code, year = candidates[n]
        return self.resolve(root, year, code)
