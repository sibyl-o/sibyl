"""Tests for FuturesContractRegistry — calendar correctness and front-month
resolution.

Calendar tests are golden values derived from CME / CBOT / CFE published
expiry dates. If a test fails after a config change, verify the live
calendar against the exchange's official spec sheet — the test is the
authority, not the test author's intuition.
"""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.markets.futures_registry import (
    MONTH_CODE_TO_MONTH,
    FuturesContractRegistry,
)
from sibyl.markets.instruments import Exchange, SettlementType


@pytest.fixture(scope="module")
def registry() -> FuturesContractRegistry:
    return FuturesContractRegistry()


# ---------------------------------------------------------------------------
# Family loading
# ---------------------------------------------------------------------------


def test_all_seed_families_load(registry: FuturesContractRegistry) -> None:
    """All 34 families load — 20 Phase 0 seeds + 14 FU1 substrate additions."""
    expected = {
        # Phase 0 seeds (2026-05-02)
        "ES",
        "MES",
        "NQ",
        "MNQ",
        "RTY",
        "M2K",
        "ZB",
        "ZN",
        "ZF",
        "ZT",
        "CL",
        "NG",
        "GC",
        "SI",
        "HG",
        "6E",
        "6J",
        "6B",
        "VX",
        "VXM",
        # FU1 substrate (2026-05-24) — see docs/scoping/2026-05-24_fu1_root_list.md
        "YM",
        "MYM",
        "ZC",
        "ZW",
        "ZS",
        "ZL",
        "ZM",
        "6A",
        "6C",
        "6S",
        "PL",
        "PA",
        "HO",
        "RB",
        "BZ",
    }
    actual = set(registry.all_roots())
    assert actual == expected, f"missing: {expected - actual}, extra: {actual - expected}"


def test_es_spec_values(registry: FuturesContractRegistry) -> None:
    es = registry.family("ES")
    assert es.exchange == Exchange.CME
    assert es.multiplier_cents == 50
    assert es.tick_size_cents == 25
    assert es.point_value_cents == 5000
    assert es.settlement_type == SettlementType.CASH
    assert es.contract_months == ("H", "M", "U", "Z")


def test_zn_is_physical_with_fnd(registry: FuturesContractRegistry) -> None:
    zn = registry.family("ZN")
    assert zn.settlement_type == SettlementType.PHYSICAL
    assert zn.fnd_offset_days == -30


def test_unknown_family_raises(registry: FuturesContractRegistry) -> None:
    with pytest.raises(KeyError, match="Unknown futures family"):
        registry.family("XYZ")


# ---------------------------------------------------------------------------
# Expiry calendar — CME third-Friday rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("year", "month_code", "expected"),
    [
        (2026, "M", date(2026, 6, 19)),  # June 2026 third Fri = 19th
        (2026, "U", date(2026, 9, 18)),  # Sept 2026 third Fri = 18th
        (2026, "Z", date(2026, 12, 18)),  # Dec 2026 third Fri = 18th
        (2027, "H", date(2027, 3, 19)),  # March 2027
    ],
)
def test_es_expiry_third_friday(
    registry: FuturesContractRegistry, year: int, month_code: str, expected: date
) -> None:
    assert registry.expiry_for("ES", year, month_code) == expected


# ---------------------------------------------------------------------------
# Front-month resolution
# ---------------------------------------------------------------------------


def test_front_month_es_in_may_2026_is_june(registry: FuturesContractRegistry) -> None:
    """As of 2026-05-02, ES front month should be ESM26 (June 2026)."""
    inst = registry.front_month("ES", as_of=date(2026, 5, 2))
    assert inst.root == "ES"
    assert inst.contract_month == "M26"
    assert inst.expiry_date == date(2026, 6, 19)


def test_front_month_es_after_june_expiry_rolls_to_september(
    registry: FuturesContractRegistry,
) -> None:
    """As of 2026-06-20 (one day after ESM26 expiry), front = ESU26."""
    inst = registry.front_month("ES", as_of=date(2026, 6, 20))
    assert inst.contract_month == "U26"
    assert inst.expiry_date == date(2026, 9, 18)


def test_back_month_es_after_front(registry: FuturesContractRegistry) -> None:
    """Back month (n=1) is one cycle past the front."""
    front = registry.front_month("ES", as_of=date(2026, 5, 2))
    back = registry.back_month("ES", as_of=date(2026, 5, 2), n=1)
    assert front.contract_month == "M26"
    assert back.contract_month == "U26"
    assert back.expiry_date > front.expiry_date


def test_front_month_zn_carries_fnd(registry: FuturesContractRegistry) -> None:
    """Treasuries (physical settlement) must populate first_notice_day."""
    inst = registry.front_month("ZN", as_of=date(2026, 5, 2))
    assert inst.first_notice_day is not None
    assert inst.last_trading_day is not None
    # FND is offset_days=-30 before expiry
    assert (inst.last_trading_day - inst.first_notice_day).days == 30


def test_front_month_es_no_fnd_for_cash_settled(
    registry: FuturesContractRegistry,
) -> None:
    inst = registry.front_month("ES", as_of=date(2026, 5, 2))
    assert inst.first_notice_day is None  # ES is cash-settled


# ---------------------------------------------------------------------------
# Resolve specific contract
# ---------------------------------------------------------------------------


def test_resolve_specific_contract(registry: FuturesContractRegistry) -> None:
    inst = registry.resolve("ES", 2026, "M")
    assert inst.contract_month == "M26"
    assert inst.exchange == Exchange.CME
    assert inst.multiplier_cents == 50


def test_resolve_invalid_month_code(registry: FuturesContractRegistry) -> None:
    """ES does not have January (F) — only quarterly H/M/U/Z."""
    with pytest.raises(ValueError, match="not in active cycle"):
        registry.resolve("ES", 2026, "F")


# ---------------------------------------------------------------------------
# VIX — wednesday-30d-before-third-friday-of-next-month rule
# ---------------------------------------------------------------------------


def test_vx_expiry_may_2026(registry: FuturesContractRegistry) -> None:
    """VXK26 (May 2026): expires Wednesday 30d before third Friday of June 2026.
    Third Friday of June 2026 = 2026-06-19. 30 days before = 2026-05-20.
    """
    expiry = registry.expiry_for("VX", 2026, "K")
    assert expiry == date(2026, 5, 20)


# ---------------------------------------------------------------------------
# Smoke: every family's front-month resolves without raising
# ---------------------------------------------------------------------------


def test_every_family_resolves_a_front_month(
    registry: FuturesContractRegistry,
) -> None:
    """Smoke test: registry must produce a valid front month for every seeded
    family on any reasonable date."""
    today = date(2026, 5, 2)
    for root in registry.all_roots():
        inst = registry.front_month(root, as_of=today)
        assert inst.root == root
        assert inst.expiry_date >= today
        assert inst.multiplier_cents > 0
        assert inst.tick_size_cents > 0


def test_month_code_mapping_complete() -> None:
    """All 12 CME month codes must be present."""
    assert len(MONTH_CODE_TO_MONTH) == 12
    assert set(MONTH_CODE_TO_MONTH.values()) == set(range(1, 13))
