"""Synthetic D0 opener seed (Phase 3 / WS-D)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from sibyl.ipc.book_seed import (
    CANONICAL_SCENARIOS,
    CRYPTO_OPTION_MULTIPLIER,
    EQUITY_OPTION_MULTIPLIER,
    SeedScenario,
    option_opener_leg,
    seed_book,
)
from sibyl.ipc.book_state import (
    BookPosition,
    BookReader,
    BookState,
    BookWriter,
    LegGreeks,
    net_greeks_by_leg_group,
)

_AS_OF = date(2026, 6, 5)


@pytest.fixture()
def base(tmp_path: Path) -> str:
    return str(tmp_path / "sibyl-dx")


class TestCanonicalScenarios:
    @pytest.mark.parametrize("name", ["btc_call", "eth_call", "spy_put"])
    def test_scenario_seeds_and_round_trips(self, base: str, name: str) -> None:
        scenario = CANONICAL_SCENARIOS[name](as_of=_AS_OF)
        writer = BookWriter(writer_id="book-seed", base_dir=base)
        written = seed_book(writer, scenario)
        read = BookReader(base_dir=base).read()
        assert read is not None
        assert read.sequence == written.sequence == 1
        assert len(read.positions) == len(scenario.positions) == 1
        assert read.positions[0].instrument_id == scenario.positions[0].instrument_id

    @pytest.mark.parametrize(
        ("name", "underlying", "opt", "mult"),
        [
            ("btc_call", "BTC", "call", CRYPTO_OPTION_MULTIPLIER),
            ("eth_call", "ETH", "call", CRYPTO_OPTION_MULTIPLIER),
            ("spy_put", "SPY", "put", EQUITY_OPTION_MULTIPLIER),
        ],
    )
    def test_opener_leg_metadata(self, name: str, underlying: str, opt: str, mult: int) -> None:
        scenario = CANONICAL_SCENARIOS[name](as_of=_AS_OF)
        leg = scenario.positions[0]
        assert leg.kind == "option"
        assert leg.underlying == underlying
        assert leg.option_type == opt
        assert leg.multiplier == mult
        assert leg.leg_group_id  # non-empty: binds opener to its hedge
        # money is integer cents
        assert isinstance(leg.strike_cents, int) and leg.strike_cents > 0
        assert isinstance(leg.avg_price_cents, int) and leg.avg_price_cents > 0
        # the underlying has a spot the hedger needs to price/hedge
        assert underlying in scenario.spot_by_underlying

    @pytest.mark.parametrize("name", ["btc_call", "eth_call", "spy_put"])
    def test_expiry_is_forward_not_stale(self, name: str) -> None:
        # The stale config legs (28MAR26 / SPY250620) must NOT leak in — a today
        # seed is always non-expired.
        scenario = CANONICAL_SCENARIOS[name](as_of=_AS_OF)
        expiry = date.fromisoformat(scenario.positions[0].expiry)
        assert expiry > _AS_OF

    def test_factories_rederive_each_call(self) -> None:
        # CANONICAL_SCENARIOS holds factories, not instances — two calls with
        # different as_of give different (forward) expiries.
        a = CANONICAL_SCENARIOS["btc_call"](as_of=date(2026, 1, 1))
        b = CANONICAL_SCENARIOS["btc_call"](as_of=date(2026, 6, 1))
        assert a.positions[0].expiry != b.positions[0].expiry


class TestOptionOpenerLeg:
    def test_rejects_bad_option_type(self) -> None:
        with pytest.raises(ValueError, match="option_type"):
            option_opener_leg(
                underlying="SPY",
                option_type="straddle",
                strike_cents=45000,
                premium_cents=800,
                expiry=_AS_OF,
                leg_group_id="g",
            )

    def test_instrument_id_encodes_fields(self) -> None:
        leg = option_opener_leg(
            underlying="BTC",
            option_type="call",
            strike_cents=100_000_00,
            premium_cents=5_000_00,
            expiry=date(2026, 9, 3),
            multiplier=CRYPTO_OPTION_MULTIPLIER,
            leg_group_id="g",
        )
        assert leg.instrument_id == "option:BTC-2026-09-03-100000-C"


class TestCompanionGroup:
    def test_opener_and_hedge_share_one_net_greeks_unit(self, base: str) -> None:
        # Seed the opener (long BTC call), then model the hedger appending its
        # BTC-perp short under the SAME leg_group_id. They must consolidate into
        # one net-Greeks exposure unit (the ADR-012-addendum invariant).
        scenario = CANONICAL_SCENARIOS["btc_call"](as_of=_AS_OF)
        opener = scenario.positions[0]
        group = opener.leg_group_id
        hedge = BookPosition(
            instrument_id="perp:BTC-PERP",
            quantity=-1,  # short to neutralize the call's positive delta
            avg_price_cents=90_000_00,
            kind="perp",
            leg_group_id=group,
            underlying="BTC",
        )
        state = BookState(
            sequence=1,
            writer_id="book-seed",
            written_at="2026-06-05T00:00:00.000000Z",
            spot_by_underlying=scenario.spot_by_underlying,
            positions=(opener, hedge),
        )

        def pricer(p: BookPosition, spot: int | None) -> LegGreeks:
            # call delta +0.6/contract, perp delta = quantity (1.0 each)
            return LegGreeks(delta=0.6 if p.kind == "option" else float(p.quantity))

        net = net_greeks_by_leg_group(state, pricer)
        assert set(net) == {group}  # ONE unit, not two
        assert net[group].delta == pytest.approx(0.6 + (-1.0))  # opener + hedge net


def _load_seed_script():
    """Load scripts/seed_book.py via importlib — ``scripts/`` is not on sys.path
    under the full suite (mirrors the loader in test_anomaly_publishers_bus_mirror)."""
    import importlib.util
    import sys

    if "seed_book_script" in sys.modules:
        return sys.modules["seed_book_script"]
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "seed_book_script", repo_root / "scripts" / "seed_book.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["seed_book_script"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestSeedScript:
    def test_script_seeds_and_returns_zero(self, base: str) -> None:
        rc = _load_seed_script().main(["--scenario", "btc_call", "--base-dir", base])
        assert rc == 0
        assert BookReader(base_dir=base).read() is not None

    def test_scenario_is_frozen_dataclass(self) -> None:
        s = CANONICAL_SCENARIOS["spy_put"](as_of=_AS_OF)
        assert isinstance(s, SeedScenario)
        with pytest.raises((AttributeError, Exception)):
            s.name = "mutated"  # type: ignore[misc]
