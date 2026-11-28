"""
Economics contract ID parser for Kalshi prediction markets.

Parses Kalshi economics contract IDs across four categories:

1. CPI:          KXCPI-{YYMM}           e.g., KXCPI-26FEB
2. Rate cuts:    KXRATECUTCOUNT-{DATE}   e.g., KXRATECUTCOUNT-26DEC31
3. GDP:          KXGDP-{YYQ}            e.g., KXGDP-26Q1
4. Payrolls:     KXPAYROLLS-{YYMM}      e.g., KXPAYROLLS-26FEB

Each contract resolves to a binary outcome based on government-published
data (BLS for CPI/payrolls, BEA for GDP, FOMC for rate decisions).

Usage:
    from sibyl.domains.economics.parser import EconomicsContractParser

    parser = EconomicsContractParser()
    if parser.can_handle("KXCPI-26FEB"):
        meta = parser.parse("KXCPI-26FEB")
        print(meta.contract_type)  # "cpi"
        print(meta.extra["indicator"])  # "CPI"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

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

# KXCPI-26FEB  or  KXCPI-26FEB-T3.5  (with threshold)
_CPI_PATTERN = re.compile(
    r"KXCPI-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(?:-([TB])?([\d.]+))?$",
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
# (year, month) FOMC event.
#
# The venue's own record agrees (2026-11-28, ``tests/fixtures/kalshi/
# venue_20261128_kxfeddecision/``): each code's ``custom_strike`` is H0 {"Hike": "0"},
# H25 {"Hike": "25"}, H26 {"Hike": ">25"}, C25 {"Cut": "25"}, C26 {"Cut": ">25"}; the
# rules read "If the Federal Reserve does a Hike of 25bps ..."; and the 2026-09-16
# meeting finalized "Hike 25bps", with 26SEP-H25 settling YES and 26SEP-H0 NO. Until
# then this parser read every ``H`` as a HOLD and ``basis_points`` as N*25 (H25 -> hold
# at 625bp), the #2594 mispricing. ``extra`` now carries the venue's reading: ``action``
# (H0 is "hold", every other H a "hike", C a "cut"), ``basis_points`` (N, or N-1 for the
# ">N-1" codes) and ``more_than``. ``I`` appears on no listed market; it is read as a
# hike. The settler (cli/factory._make_economics_settler) takes the venue's verdict.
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
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP[m.group(2)]
            letter = m.group(3).upper()
            n = int(m.group(4))
            # N is basis points; N = 25k + 1 is the venue's ">25k" (H26 = "Hike >25bps").
            more_than = n % 25 == 1
            basis_points = n - 1 if more_than else n
            if letter == "C":
                action = "cut"
            elif basis_points == 0 and not more_than:
                action = "hold"  # H0, "Hike 0bps": the venue's "Fed maintains rate"
            else:
                action = "hike"
            return ContractMetadata(
                domain="economics",
                contract_type="fed_decision",
                raw_id=contract_id,
                extra={
                    "indicator": "FED_DECISION",
                    "year": year,
                    "month": month,
                    "action": action,
                    "basis_points": basis_points,
                    "more_than": more_than,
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
