"""
Economics contract ID parser for Kalshi prediction markets.

Parses Kalshi economics contract IDs across four categories:

1. CPI:          KXCPI-{YYMON}-T{X}     e.g., KXCPI-26FEB-T0.3
2. Rate cuts:    KXRATECUTCOUNT-{DATE}   e.g., KXRATECUTCOUNT-26DEC31
3. GDP:          KXGDP-{YYQ}            e.g., KXGDP-26Q1
4. Payrolls:     KXPAYROLLS-{YYMM}      e.g., KXPAYROLLS-26FEB

Each contract resolves to a binary outcome based on government-published
data (BLS for CPI/payrolls, BEA for GDP, FOMC for rate decisions).

Usage:
    from sibyl.domains.economics.parser import EconomicsContractParser

    parser = EconomicsContractParser()
    if parser.can_handle("KXCPI-26FEB-T0.3"):
        meta = parser.parse("KXCPI-26FEB-T0.3")
        print(meta.contract_type)  # "cpi"
        print(meta.extra["indicator"])  # "CPI"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser
from sibyl.domains.economics.targets import CPI_MOM_TARGET, FED_CATEGORIES, fed_category_fields

ECONOMICS_PREFIXES = (
    "KXCPI",
    "KXGDP",
    "KXRATECUTCOUNT",
    "KXPAYROLLS",
    "KXRETAIL",
    "KXPCE",
    "KXUNEMPLOYMENT",
    "KXFEDDECISION",
    "KXFEDCOMBO",
    "KXLCPIMAXYOY",
)

_MONTH_MAP = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

# KXCPI-26FEB-T0.3: strictly above the signed monthly reported percentage.
# Bare and B tickers have no supported outcome contract here.
_CPI_PATTERN = re.compile(
    r"KXCPI-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"-(T)([+-]?(?:\d+(?:\.\d+)?|\.\d+))$",
    re.IGNORECASE,
)

# KXGDP-26Q1  or  KXGDP-26Q1-T2.0  (legacy quarter-keyed form)
_GDP_PATTERN = re.compile(
    r"KXGDP-(\d{2})Q([1-4])(?:-([TB])?([\d.]+))?$",
    re.IGNORECASE,
)

# KXGDP-26JUL30-T1.5 — Kalshi's CURRENT form, keyed by the BEA RELEASE date
# (live-probed 2026-07-16: KXGDP-26JUL30 = Q2-2026 advance estimate,
# KXGDP-26OCT30 = Q3). The release month maps to the DATA quarter: Jan-Mar
# releases reference Q4 of the PRIOR year; Apr-Jun -> Q1; Jul-Sep -> Q2;
# Oct-Dec -> Q3 (advance/second/third estimates of one quarter all release
# within the following quarter).
_GDP_RELEASE_PATTERN = re.compile(
    r"KXGDP-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(\d{2})(?:-([TB])?([\d.]+))?$",
    re.IGNORECASE,
)

# KXRATECUTCOUNT-26DEC31  or  KXRATECUTCOUNT-26DEC31-T3
_RATECUT_PATTERN = re.compile(
    r"KXRATECUTCOUNT-(\d{2})"
    r"(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(\d{2})(?:-([TB])?([\d.]+))?$",
    re.IGNORECASE,
)

# KXPAYROLLS-26FEB  or  KXPAYROLLS-26FEB-T200
_PAYROLLS_PATTERN = re.compile(
    r"KXPAYROLLS-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(?:-([TB])?([\d.]+))?$",
    re.IGNORECASE,
)

# KXRETAIL-26FEB  or  KXRETAIL-26FEB-T0.5
_RETAIL_PATTERN = re.compile(
    r"KXRETAIL-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(?:-([TB])?([\d.]+))?$",
    re.IGNORECASE,
)

# KXPCE-26FEB  or  KXPCE-26FEB-T2.5
_PCE_PATTERN = re.compile(
    r"KXPCE-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(?:-([TB])?([\d.]+))?$",
    re.IGNORECASE,
)

# KXUNEMPLOYMENT-26FEB  or  KXUNEMPLOYMENT-26FEB-T4.0
_UNEMPLOYMENT_PATTERN = re.compile(
    r"KXUNEMPLOYMENT-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(?:-([TB])?([\d.]+))?$",
    re.IGNORECASE,
)

_MONTHS_RE = r"(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"

# KXFEDDECISION-{YY}{MON}-[HCI]{N}
#
# Verified against live Kalshi market titles (2026-05-09): N IS basis points
# (not bps/25), with a "+1" convention for the ">N" outcome:
#   H0   → "Hike rates by 0 bps"   (Fed holds, delta_bps == 0)
#   H25  → "Hike rates by 25 bps"  (delta == +25)
#   H26  → "Hike rates by >25 bps" (delta > +25; threshold = digit-1)
#   C25  → "Cut rates by 25 bps"   (delta == -25)
#   C26  → "Cut rates by >25 bps"  (delta < -25)
# The five outcomes are mutually exclusive — exactly one resolves YES per
# (year, month) FOMC event. Parser, model and settler share these categories.
_FEDDECISION_PATTERN = re.compile(
    rf"KXFEDDECISION-(\d{{2}})({_MONTHS_RE})-([HCI])(\d+)$",
    re.IGNORECASE,
)

# KXFEDCOMBO-26MAR-0-T0  (rate_change in bps/25, dissent threshold)
_FEDCOMBO_PATTERN = re.compile(
    rf"KXFEDCOMBO-(\d{{2}})({_MONTHS_RE})-([-+]?\d+)-T(\d+)$",
    re.IGNORECASE,
)

# KXLCPIMAXYOY-27-P3  or  KXLCPIMAXYOY-27-P3.5
_CPIMAXYOY_PATTERN = re.compile(
    r"KXLCPIMAXYOY-(\d{2})-P([\d.]+)$",
    re.IGNORECASE,
)

# Known release identity can still group legacy exposure without asserting
# that an unsupported strike/category has a priceable outcome.
_UNSUPPORTED_TARGET_PERIOD_PATTERN = re.compile(
    r"(KXCPI|KXFEDDECISION)-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(?:-.+)?$",
    re.IGNORECASE,
)

# Generic fallback for any economics contract
_GENERIC_PATTERN = re.compile(
    r"(KXCPI|KXGDP|KXRATECUTCOUNT|KXPAYROLLS|KXRETAIL|KXPCE|KXUNEMPLOYMENT"
    r"|KXFEDDECISION|KXFEDCOMBO|KXLCPIMAXYOY)-(.+)$",
    re.IGNORECASE,
)


class EconomicsContractParser(ContractParser):
    """Parses Kalshi economics contract IDs into structured metadata."""

    def can_handle(self, contract_id: str) -> bool:
        upper = contract_id.upper()
        return any(upper.startswith(prefix) for prefix in ECONOMICS_PREFIXES)

    def parse(self, contract_id: str) -> ContractMetadata | None:
        upper = contract_id.upper()

        # CPI contracts
        m = _CPI_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            direction = m.group(3)
            threshold = float(m.group(4)) if m.group(4) else None
            return self._make_metadata(
                contract_id,
                "CPI",
                "cpi",
                year,
                month,
                direction=direction,
                threshold=threshold,
                extra_fields={"target_contract": CPI_MOM_TARGET, "comparison": "greater"},
            )

        # GDP contracts
        m = _GDP_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            quarter = int(m.group(2))
            direction = m.group(3)
            threshold = float(m.group(4)) if m.group(4) else None
            # Map quarter to ending month
            month = quarter * 3
            return self._make_metadata(
                contract_id,
                "GDP",
                "gdp",
                year,
                month,
                direction=direction,
                threshold=threshold,
                extra_fields={"quarter": quarter},
            )

        # GDP contracts — release-date-keyed form (KXGDP-26JUL30-T1.5)
        m = _GDP_RELEASE_PATTERN.match(upper)
        if m:
            release_year = 2000 + int(m.group(1))
            release_month = _MONTH_MAP[m.group(2)]
            direction = m.group(4)
            threshold = float(m.group(5)) if m.group(5) else None
            # Release month -> data quarter (Jan-Mar releases = prior-year Q4).
            qidx = (release_month - 1) // 3  # 0..3
            if qidx == 0:
                quarter, year = 4, release_year - 1
            else:
                quarter, year = qidx, release_year
            # month = quarter END, matching the legacy form's convention (the
            # settler's release-date gate derives "month after quarter end").
            month = quarter * 3
            return self._make_metadata(
                contract_id,
                "GDP",
                "gdp",
                year,
                month,
                direction=direction,
                threshold=threshold,
                extra_fields={"quarter": quarter},
            )

        # Rate cut count contracts
        m = _RATECUT_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            day = int(m.group(3))
            direction = m.group(4)
            threshold = float(m.group(5)) if m.group(5) else None
            return self._make_metadata(
                contract_id,
                "RATE_CUTS",
                "rate_cuts",
                year,
                month,
                direction=direction,
                threshold=threshold,
                extra_fields={"day": day},
            )

        # Payrolls contracts
        m = _PAYROLLS_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            direction = m.group(3)
            # Kalshi encodes the NFP strike in RAW jobs (e.g. T20000 = 20,000
            # jobs), but the economics distribution model predicts NFP in
            # THOUSANDS (~150 = 150K jobs). Pre-fix the raw 20000 threshold was
            # compared against a ~150 distribution, so P(150 > 20000) ≈ 0 — the
            # live model_prob for KXPAYROLLS-*-T20000 was 2% (it should be ~99%),
            # producing phantom 50-60¢ "edges" the lessons flywheel flagged as
            # "systematic KXPAYROLLS miscalibration". Scale raw jobs → K-units.
            # (PAYROLLS only — CPI/GDP/PCE strikes are already in percent.)
            threshold = (float(m.group(4)) / 1000.0) if m.group(4) else None
            return self._make_metadata(
                contract_id,
                "PAYROLLS",
                "payrolls",
                year,
                month,
                direction=direction,
                threshold=threshold,
            )

        # Retail sales contracts
        m = _RETAIL_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            direction = m.group(3)
            threshold = float(m.group(4)) if m.group(4) else None
            return self._make_metadata(
                contract_id,
                "RETAIL",
                "retail",
                year,
                month,
                direction=direction,
                threshold=threshold,
            )

        # PCE price index contracts
        m = _PCE_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            direction = m.group(3)
            threshold = float(m.group(4)) if m.group(4) else None
            return self._make_metadata(
                contract_id,
                "PCE",
                "pce",
                year,
                month,
                direction=direction,
                threshold=threshold,
            )

        # Unemployment rate contracts
        m = _UNEMPLOYMENT_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            direction = m.group(3)
            threshold = float(m.group(4)) if m.group(4) else None
            return self._make_metadata(
                contract_id,
                "UNEMPLOYMENT",
                "unemployment",
                year,
                month,
                direction=direction,
                threshold=threshold,
            )

        # Fed decision contracts (hold/cut/hike)
        m = _FEDDECISION_PATTERN.match(upper)
        if m and m.group(3) + m.group(4) in FED_CATEGORIES:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            return ContractMetadata(
                domain="economics",
                contract_type="fed_decision",
                raw_id=contract_id,
                extra={
                    "indicator": "FED_DECISION",
                    "year": year,
                    "month": month,
                    **fed_category_fields(m.group(3) + m.group(4)),
                },
            )

        # Fed combo contracts (rate decision + dissent threshold)
        m = _FEDCOMBO_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            rate_change = int(m.group(3)) * 25
            dissent_threshold = int(m.group(4))
            return ContractMetadata(
                domain="economics",
                contract_type="fed_combo",
                raw_id=contract_id,
                extra={
                    "indicator": "FED_COMBO",
                    "year": year,
                    "month": month,
                    "rate_change": rate_change,
                    "dissent_threshold": dissent_threshold,
                },
            )

        # CPI max YoY contracts (annual ceiling)
        m = _CPIMAXYOY_PATTERN.match(upper)
        if m:
            year = 2000 + int(m.group(1))
            threshold = float(m.group(2))
            return ContractMetadata(
                domain="economics",
                contract_type="cpi_max_yoy",
                raw_id=contract_id,
                extra={
                    "indicator": "CPI_MAX_YOY",
                    "year": year,
                    "threshold": threshold,
                    "direction": "above",
                },
            )

        # Retain only a known release identity for portfolio grouping. No
        # threshold, action or compatible target is inferred for these shapes.
        m = _UNSUPPORTED_TARGET_PERIOD_PATTERN.match(upper)
        if m:
            is_cpi = m.group(1) == "KXCPI"
            return self._make_metadata(
                contract_id,
                "CPI" if is_cpi else "FED_DECISION",
                "cpi" if is_cpi else "fed_decision",
                2000 + int(m.group(2)),
                _MONTH_MAP[m.group(3)],
                extra_fields={"target_error": "unsupported_contract"},
            )

        # Generic fallback
        m = _GENERIC_PATTERN.match(upper)
        if m:
            prefix = m.group(1)
            suffix = m.group(2)
            indicator_map = {
                "KXCPI": "CPI",
                "KXGDP": "GDP",
                "KXRATECUTCOUNT": "RATE_CUTS",
                "KXPAYROLLS": "PAYROLLS",
                "KXRETAIL": "RETAIL",
                "KXPCE": "PCE",
                "KXUNEMPLOYMENT": "UNEMPLOYMENT",
                "KXFEDDECISION": "FED_DECISION",
                "KXFEDCOMBO": "FED_COMBO",
                "KXLCPIMAXYOY": "CPI_MAX_YOY",
            }
            return ContractMetadata(
                domain="economics",
                contract_type="generic",
                raw_id=contract_id,
                extra={
                    "indicator": indicator_map.get(prefix, prefix),
                    "suffix": suffix,
                    **(
                        {"target_error": "unsupported_contract"}
                        if prefix in {"KXCPI", "KXFEDDECISION"}
                        else {}
                    ),
                },
            )

        return None

    @staticmethod
    def _make_metadata(
        contract_id: str,
        indicator: str,
        contract_type: str,
        year: int,
        month: int,
        *,
        direction: str | None = None,
        threshold: float | None = None,
        extra_fields: dict | None = None,
    ) -> ContractMetadata:
        """Build ContractMetadata from parsed economics fields."""
        extra: dict = {
            "indicator": indicator,
            "year": year,
            "month": month,
        }
        if direction:
            extra["direction"] = "above" if direction == "T" else "below"
        if threshold is not None:
            extra["threshold"] = threshold
        if extra_fields:
            extra.update(extra_fields)

        return ContractMetadata(
            domain="economics",
            contract_type=contract_type,
            raw_id=contract_id,
            extra=extra,
        )
