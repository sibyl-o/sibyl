"""Tests for crypto contract parser."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.parser import (
    SUPPORTED_STRIKE_TYPES,
    CryptoContractParser,
)

# Two REAL Kalshi tickers from one event, same `T` prefix letter, opposite
# directions (public read of api.elections.kalshi.com .../markets, 2026-09-16).
# They are the whole reason the letter may not be mapped to a direction.
LIVE_T_GREATER = {
    "ticker": "KXBTC-26SEP1717-T85249.99",
    "strike_type": "greater",
    "floor_strike": 85249.99,
    "cap_strike": None,
}
LIVE_T_LESS = {
    "ticker": "KXBTC-26SEP1717-T65750",
    "strike_type": "less",
    "floor_strike": None,
    "cap_strike": 65750,
}
# A `B` ticker that is a two-sided band, not a "below" (live GET of
# KXBTC-26AUG2909-B69750 returned status=finalized result=no strike_type=between
# floor_strike=69700 expiration_value=77583.15).
LIVE_B_BETWEEN = {
    "ticker": "KXBTC-26AUG2909-B69750",
    "strike_type": "between",
    "floor_strike": 69700,
    "cap_strike": 69799.99,
}


def _discover_domain_plugins() -> list:
    """Every ``*DomainPlugin`` under ``sibyl.domains.<name>.plugin``, instantiated.

    Walked rather than listed so a domain added later is covered without anyone
    remembering to edit a tuple here. A plugin that will not construct with no
    arguments FAILS this helper rather than being skipped: a silently-skipped
    plugin is exactly the hole the walk exists to close.
    """
    import importlib
    import pkgutil

    import sibyl.domains

    plugins = []
    for mod in pkgutil.iter_modules(sibyl.domains.__path__):
        if not mod.ispkg:
            continue
        try:
            module = importlib.import_module(f"sibyl.domains.{mod.name}.plugin")
        except ModuleNotFoundError:
            continue  # a domain package with no plugin module is not a claimant
        for attr in dir(module):
            if not attr.endswith("DomainPlugin") or attr.startswith("_"):
                continue
            cls = getattr(module, attr)
            if not isinstance(cls, type) or cls.__module__ != module.__name__:
                continue  # re-export or the ABC, not this domain's plugin
            plugins.append(cls())
    return plugins


@pytest.fixture(autouse=True)
def _clear_scanned_cache():
    """The scanned-market cache is process-global; isolate every test."""
    from sibyl.domains.crypto.bracket_scan import clear_scanned_markets

    clear_scanned_markets()
    yield
    clear_scanned_markets()


@pytest.fixture
def parser() -> CryptoContractParser:
    return CryptoContractParser()


class TestCanHandle:
    def test_btc_contract(self, parser):
        assert parser.can_handle("KXBTC-260215-T95000")

    def test_eth_contract(self, parser):
        assert parser.can_handle("KXETH-260215-T3000")

    def test_case_insensitive(self, parser):
        assert parser.can_handle("kxbtc-260215-T95000")

    def test_nfl_not_handled(self, parser):
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_empty_not_handled(self, parser):
        assert not parser.can_handle("")

    def test_random_not_handled(self, parser):
        assert not parser.can_handle("RANDOM-CONTRACT")


class TestParseFailsClosedWithoutVenueGeometry:
    """#2283: the ticker letter is a rung LABEL, not a direction.

    ``parse`` may return metadata only when the venue's own ``strike_type`` is
    in the scan cache. With a cold cache it refuses, whatever the letter.
    """

    @pytest.mark.parametrize(
        "contract_id",
        [
            "KXBTC-260215-T95000",  # numeric form, T
            "KXBTC-260215-B95000",  # numeric form, B
            "KXBTC-26FEB2017-T54750",  # alpha form, T
            "KXETH-26JUN0213-B2080",  # alpha form, B
            "KXBTC-26SEP1717-T85249.99",  # live ticker, venue says "greater"
            "KXBTC-26SEP1717-T65750",  # live ticker, venue says "less"
            "KXBTC-WEEKLY-2026-05",  # generic fallback form
        ],
    )
    def test_uncached_contract_is_refused(self, parser, contract_id):
        assert parser.parse(contract_id) is None

    def test_refusal_is_logged_not_silent(self, parser, caplog):
        with caplog.at_level("WARNING"):
            parser.parse("KXBTC-260215-T95000")
        assert "KXBTC-260215-T95000" in caplog.text

    def test_non_crypto_ticker_is_refused_without_a_warning(self, parser, caplog):
        # Not our domain: silent None, so routing another domain's contract past
        # this parser does not fill the log.
        with caplog.at_level("WARNING"):
            assert parser.parse("KXNFL-26-WIN-KC") is None
        assert caplog.text == ""

    def test_cached_contract_is_parsed_from_the_venue_geometry(self, parser):
        from sibyl.domains.crypto.bracket_scan import register_scanned_markets

        register_scanned_markets([LIVE_B_BETWEEN])
        meta = parser.parse(LIVE_B_BETWEEN["ticker"])
        assert meta is not None
        assert meta.contract_type == "price_between"
        assert meta.extra["floor"] == 69700
        assert meta.extra["cap"] == 69799.99

    def test_a_different_cached_contract_does_not_vouch_for_this_one(self, parser):
        from sibyl.domains.crypto.bracket_scan import register_scanned_markets

        register_scanned_markets([LIVE_T_GREATER])
        assert parser.parse(LIVE_T_LESS["ticker"]) is None


class TestSameLetterOppositeDirections:
    """The measurement that kills the heuristic: one event, one letter, two
    directions. Only the venue's ``strike_type`` separates them."""

    def test_t_ticker_can_be_greater(self, parser):
        meta = parser.parse_from_market(LIVE_T_GREATER)
        assert meta is not None
        assert meta.contract_type == "price_above"
        assert meta.extra["direction"] == "above"
        assert meta.extra["strike"] == 85249.99

    def test_the_other_t_ticker_of_the_same_event_is_less(self, parser):
        meta = parser.parse_from_market(LIVE_T_LESS)
        assert meta is not None
        assert meta.contract_type == "price_below"
        assert meta.extra["direction"] == "below"
        assert meta.extra["strike"] == 65750

    def test_b_ticker_can_be_a_between_band(self, parser):
        meta = parser.parse_from_market(LIVE_B_BETWEEN)
        assert meta is not None
        assert meta.contract_type == "price_between"
        assert meta.extra["direction"] == "between"

    def test_the_two_t_tickers_share_an_event_and_a_letter(self):
        # Guards the fixture itself: if these ever stop being the same event or
        # stop sharing the letter, the tests above prove nothing.
        a, b = LIVE_T_GREATER["ticker"], LIVE_T_LESS["ticker"]
        assert a.rsplit("-", 1)[0] == b.rsplit("-", 1)[0]
        assert a.rsplit("-", 1)[1][0] == b.rsplit("-", 1)[1][0] == "T"


class TestParseFromMarket:
    """Authoritative bracket-aware parse using a scanned Kalshi market object."""

    def test_between_bracket_yields_price_between(self, parser):
        market = {
            "ticker": "KXETH-26JUN0213-B2080",
            "strike_type": "between",
            "floor_strike": 2070.0,
            "cap_strike": 2089.99,
        }
        meta = parser.parse_from_market(market)
        assert meta is not None
        assert meta.contract_type == "price_between"
        assert meta.extra["direction"] == "between"
        assert meta.extra["strike_type"] == "between"
        assert meta.extra["floor"] == 2070.0
        assert meta.extra["cap"] == 2089.99
        assert meta.extra["asset"] == "ETH"
        # expiry still recovered from the ticker string
        assert meta.extra["expiry_year"] == 2026
        assert meta.extra["expiry_month"] == 6
        assert meta.extra["expiry_day"] == 2

    def test_greater_tail_is_price_above(self, parser):
        market = {
            "ticker": "KXBTC-26JUN0213-T81799.99",
            "strike_type": "greater",
            "floor_strike": 81799.99,
            "cap_strike": None,
        }
        meta = parser.parse_from_market(market)
        assert meta is not None
        assert meta.contract_type == "price_above"
        assert meta.extra["direction"] == "above"
        assert meta.extra["strike"] == 81799.99
        assert meta.extra["floor"] == 81799.99
        assert meta.extra["cap"] is None

    def test_less_tail_is_price_below(self, parser):
        market = {
            "ticker": "KXETH-26JUN0213-T1230",
            "strike_type": "less",
            "floor_strike": None,
            "cap_strike": 1230,
        }
        meta = parser.parse_from_market(market)
        assert meta is not None
        assert meta.contract_type == "price_below"
        assert meta.extra["direction"] == "below"
        assert meta.extra["strike"] == 1230
        assert meta.extra["cap"] == 1230

    def test_missing_strike_type_is_refused(self, parser):
        assert parser.parse_from_market({"ticker": "KXBTC-260215-T95000"}) is None

    def test_null_strike_type_is_refused(self, parser):
        market = {"ticker": "KXBTC-260215-T95000", "strike_type": None}
        assert parser.parse_from_market(market) is None

    def test_unrecognized_strike_type_is_refused(self, parser):
        # A value with no mapping here — `"custom"` is the example, whether or
        # not Kalshi itself ever emits it. Returning the ticker-letter type "so
        # the caller can skip it knowingly" is exactly the silent wrong
        # direction the refusal replaces.
        market = {
            "ticker": "KXBTC-260215-T95000",
            "strike_type": "custom",
            "floor_strike": 95000,
        }
        assert parser.parse_from_market(market) is None

    def test_a_supported_type_with_no_geometry_mapping_is_refused(self, parser, monkeypatch):
        """The branch that is unreachable today, made reachable on purpose.

        ``parse_from_market`` maps ``greater``/``less``/``between`` and ends in
        an ``else`` that refuses. While ``SUPPORTED_STRIKE_TYPES`` holds exactly
        those three, nothing can reach that ``else`` — so reverting it to a bare
        ``else`` that maps anything left over onto ``price_between`` leaves the
        whole suite green. Six independent reviewers named that as the one
        surviving mutation in the change.

        Widening the tuple is what a future Kalshi type would do, and it is the
        one line of the edit that has to fail closed: silently inheriting
        ``price_between`` would be #2283 again through a new door.
        """
        import sibyl.domains.crypto.parser as parser_mod

        monkeypatch.setattr(
            parser_mod, "SUPPORTED_STRIKE_TYPES", ("greater", "less", "between", "quadruple")
        )
        market = {
            "ticker": "KXBTC-260215-T95000",
            "strike_type": "quadruple",
            "floor_strike": 95000,
            "cap_strike": 96000,
        }
        assert parser.parse_from_market(market) is None, (
            "a supported strike_type with no geometry mapping was priced anyway"
        )

    def test_that_branch_logs_which_type_it_could_not_map(self, parser, monkeypatch, caplog):
        # Fail-closed is necessary but not sufficient: a silent refusal of a
        # newly-added type looks exactly like the venue never sending it.
        import sibyl.domains.crypto.parser as parser_mod

        monkeypatch.setattr(
            parser_mod, "SUPPORTED_STRIKE_TYPES", ("greater", "less", "between", "quadruple")
        )
        with caplog.at_level("WARNING", logger="sibyl.domains.crypto.parser"):
            parser.parse_from_market({"ticker": "KXBTC-260215-T95000", "strike_type": "quadruple"})
        assert "quadruple" in caplog.text
        assert "KXBTC-260215-T95000" in caplog.text

    def test_the_market_refusal_is_logged_too(self, parser, caplog):
        # `parse` has `test_refusal_is_logged_not_silent`; this path had no
        # equivalent, so deleting its warning passed every test in the file.
        # A loud refusal that nothing pins is a claim, not a property.
        with caplog.at_level("WARNING", logger="sibyl.domains.crypto.parser"):
            parser.parse_from_market({"ticker": "KXBTC-260215-T95000", "strike_type": "custom"})
        assert "KXBTC-260215-T95000" in caplog.text
        assert "custom" in caplog.text

    def test_unparseable_ticker_returns_none(self, parser):
        assert parser.parse_from_market({"ticker": "NOTACRYPTO"}) is None

    def test_a_synthetic_market_dict_carries_no_geometry_and_is_refused(self, parser):
        # `markets_to_synthetic` wraps offline/CI contract ids as bare
        # `{"ticker": ...}` dicts. Nothing else drove one through
        # `parse_from_market`, so adding a `"strike_type": "greater"` there
        # would have resurrected the letter heuristic at exactly the boundary
        # this PR closes, undetected.
        from sibyl.domains.crypto.bracket_scan import markets_to_synthetic

        synthetic = markets_to_synthetic(["KXBTC-260215-T95000", "KXBTC-260215-B95000"])
        assert synthetic, "generator produced nothing — the assertion below would be vacuous"
        for market in synthetic:
            assert "strike_type" not in market
            assert parser.parse_from_market(market) is None


class TestTheStringParseCarriesNoGeometry:
    """`_parse_string` still returns a `ContractMetadata`, so nail it shut.

    It is the object the module argues must never reach a model: a marker type
    the model does not branch on, and no `direction` to default from. The tests
    that used to lock its `contract_type` asserted the letter heuristic and were
    deleted with it, which left the footgun unasserted.
    """

    @pytest.mark.parametrize(
        "contract_id",
        ["KXBTC-260215-T95000", "KXBTC-260215-B95000", "KXETH-26JUN0213-B2080"],
    )
    def test_it_is_never_a_directional_type(self, parser, contract_id):
        from sibyl.domains.crypto.parser import UNVERIFIED_GEOMETRY

        base = parser._parse_string(contract_id)
        assert base is not None
        assert base.contract_type == UNVERIFIED_GEOMETRY
        assert base.contract_type not in ("price_above", "price_below", "price_between")
        assert "direction" not in base.extra

    def test_the_marker_is_not_a_value_the_model_prices(self):
        # If someone ever sets UNVERIFIED_GEOMETRY = "price_above", every other
        # test here still passes and the model silently prices a string parse.
        from sibyl.domains.crypto.parser import UNVERIFIED_GEOMETRY

        assert UNVERIFIED_GEOMETRY not in ("price_above", "price_below", "price_between")


class TestExpiryFieldsCarryNoGeometry:
    """``parse_expiry_fields`` is the opt-in for the facts the string DOES hold."""

    def test_returns_the_expiry_instant(self, parser):
        fields = parser.parse_expiry_fields("KXBTC-26FEB2017-B69000")
        assert fields is not None
        assert fields["asset"] == "BTC"
        assert fields["expiry_year"] == 2026
        assert fields["expiry_month"] == 2
        assert fields["expiry_day"] == 20
        assert fields["expiry_hour_utc"] == 22  # 17:00 EST -> 22:00 UTC

    def test_carries_no_direction_key(self, parser):
        for cid in ("KXBTC-260215-T95000", "KXBTC-260215-B95000", "KXBTC-26FEB2017-T54750"):
            fields = parser.parse_expiry_fields(cid)
            assert fields is not None
            assert "direction" not in fields

    def test_is_a_plain_dict_not_contract_metadata(self, parser):
        from sibyl.domains.base import ContractMetadata

        fields = parser.parse_expiry_fields("KXBTC-260215-T95000")
        assert type(fields) is dict
        assert not isinstance(fields, ContractMetadata)

    def test_cannot_be_used_where_a_parsed_contract_is_expected(self, parser):
        # The type is the guard: a consumer that reaches for `.contract_type`
        # gets an AttributeError, not a direction it was never told.
        fields = parser.parse_expiry_fields("KXBTC-260215-T95000")
        with pytest.raises(AttributeError):
            fields.contract_type  # noqa: B018

    def test_unknown_ticker_returns_none(self, parser):
        assert parser.parse_expiry_fields("NOTACRYPTO") is None

    def test_cache_key_separates_the_two_rungs_of_one_event(self, parser):
        # The letter survives in the cache key (a T rung and a B rung of one
        # event are different contracts) without being read as a direction.
        t = parser.parse_expiry_fields("KXBTC-260215-T95000")
        b = parser.parse_expiry_fields("KXBTC-260215-B95000")
        assert t["cache_key"] != b["cache_key"]

    def test_cache_key_deterministic(self, parser):
        a = parser.parse_expiry_fields("KXBTC-260215-T95000")
        b = parser.parse_expiry_fields("KXBTC-260215-T95000")
        assert a["cache_key"] == b["cache_key"]

    def test_cache_key_separates_strikes(self, parser):
        a = parser.parse_expiry_fields("KXBTC-260215-T95000")
        b = parser.parse_expiry_fields("KXBTC-260215-T100000")
        assert a["cache_key"] != b["cache_key"]


class TestNoUnverifiedMetadataEscapes:
    """The caller-facing invariant, stated once.

    Every ``ContractMetadata`` this parser hands out carries a ``strike_type``
    the VENUE supplied. So a caller cannot hold a crypto metadata object whose
    direction was guessed — there is no such object to hold.
    """

    CANDIDATES = [
        "KXBTC-260215-T95000",
        "KXBTC-260215-B95000",
        "KXBTC-26FEB2017-B69000",
        "KXBTC-26SEP1717-T85249.99",
        "KXBTC-26SEP1717-T65750",
        "KXETH-26JUN0213-B2080",
        "KXBTCD-260430-T100000",
        "KXBTC-WEEKLY-2026-05",
        "NOTACRYPTO",
    ]

    @pytest.mark.parametrize("contract_id", CANDIDATES)
    def test_parse_output_always_carries_a_venue_strike_type(self, parser, contract_id):
        meta = parser.parse(contract_id)
        if meta is None:
            return
        assert meta.extra.get("strike_type") in SUPPORTED_STRIKE_TYPES

    @pytest.mark.parametrize("contract_id", CANDIDATES)
    def test_parse_from_market_output_always_carries_a_venue_strike_type(self, parser, contract_id):
        meta = parser.parse_from_market({"ticker": contract_id})
        if meta is None:
            return
        assert meta.extra.get("strike_type") in SUPPORTED_STRIKE_TYPES

    def test_registry_routing_refuses_an_unscanned_crypto_contract(self):
        # The production path: DomainRegistry.parse_contract -> parse(str).
        # `directional`/`hybrid` both `return None` on a None metadata, so the
        # refusal is what stops the signal.
        from sibyl.domains.crypto.plugin import CryptoDomainPlugin
        from sibyl.domains.registry import DomainRegistry

        registry = DomainRegistry()
        registry.register(CryptoDomainPlugin())
        assert registry.parse_contract("KXBTC-26SEP1717-T65750") is None

    def test_registry_routing_parses_a_scanned_crypto_contract(self):
        from sibyl.domains.crypto.bracket_scan import register_scanned_markets
        from sibyl.domains.crypto.plugin import CryptoDomainPlugin
        from sibyl.domains.registry import DomainRegistry

        register_scanned_markets([LIVE_T_LESS])
        registry = DomainRegistry()
        registry.register(CryptoDomainPlugin())
        meta = registry.parse_contract(LIVE_T_LESS["ticker"])
        assert meta is not None
        assert meta.contract_type == "price_below"

    @pytest.mark.parametrize(
        "contract_id",
        [
            "KXBTC-260430-T95000",
            "KXETH-26JUN0213-B2080",
            "KXBTCD-260430-T100000",
            "KXBTC-WEEKLY-2026-05",
        ],
    )
    def test_no_other_domain_claims_a_refused_crypto_contract(self, contract_id, caplog):
        """A refusal must end the routing loop, not hand the contract onward.

        ``DomainRegistry.parse_contract`` iterates parsers and returns the first
        non-``None``. Before #2283 crypto always answered, so the loop never got
        past it; now it can, and the question "does anyone downstream claim a
        ``KXBTC-*`` ticker?" becomes load-bearing — a re-route would mean a
        crypto contract priced by another domain's model.

        The plugin set is DISCOVERED, not listed. An earlier revision named six
        plugins inline; deleting one from that tuple left the suite green while
        the docstring went on claiming "the whole plugin set", and it silently
        omitted ``equities`` and ``futures``, which ship plugins too. A list you
        maintain by hand is a second copy of a fact, and copies drift.
        """
        from sibyl.domains.registry import DomainRegistry

        plugins = _discover_domain_plugins()
        # Guard the discovery itself: if the walk silently found nothing (a
        # rename, a moved package), every assertion below passes vacuously.
        names = {p.name for p in plugins}
        assert "crypto" in names, f"discovery did not find the crypto plugin: {sorted(names)}"
        assert len(plugins) >= 6, f"discovery found only {sorted(names)} — too few to fall through"

        registry = DomainRegistry()
        for plugin in plugins:
            registry.register(plugin)

        claimers = [name for name, p in registry._parsers if p.can_handle(contract_id)]
        assert claimers == ["crypto"], (
            f"{contract_id} is claimed by {claimers}; a crypto refusal would fall "
            f"through to the next claimant instead of ending the loop"
        )
        with caplog.at_level("WARNING", logger="sibyl.domains.registry"):
            assert registry.parse_contract(contract_id) is None
        # The parser docstring tells the next reader this line exists; pin it so
        # the prose cannot outlive the code. A silent fall-through here would
        # make "crypto claimed it and then declined" indistinguishable from
        # "no domain recognized this ticker at all".
        assert "claimed can_handle but parse returned None" in caplog.text


class TestLedgerGeometryStamping:
    """``crypto_scalar_bracket_fields`` writes the RPS partition geometry onto an
    append-only ledger row. It used to synthesize ``greater``/``less`` from the
    ticker letter when the scan cache was cold."""

    class _Sig:
        def __init__(self, contract_id: str) -> None:
            self.contract_id = contract_id

    def test_cold_cache_stamps_no_geometry(self):
        from sibyl.execution.crypto_bracket_fields import crypto_scalar_bracket_fields

        event, strike_type, floor, cap = crypto_scalar_bracket_fields(
            self._Sig("KXBTC-26SEP1717-T65750")
        )
        assert event  # the event key is a pure string split — still available
        assert strike_type is None
        assert floor is None
        assert cap is None

    def test_scanned_contract_stamps_the_venue_geometry(self):
        from sibyl.domains.crypto.bracket_scan import register_scanned_markets
        from sibyl.execution.crypto_bracket_fields import crypto_scalar_bracket_fields

        register_scanned_markets([LIVE_T_LESS])
        _, strike_type, floor, cap = crypto_scalar_bracket_fields(self._Sig(LIVE_T_LESS["ticker"]))
        assert strike_type == "less"
        assert floor is None
        assert cap == 65750.0

    def test_horizon_bucket_survives_a_cold_cache(self):
        # The expiry IS in the ticker, so the horizon bucket must keep working
        # for a contract whose DIRECTION we refuse to guess.
        from datetime import UTC, datetime

        from sibyl.execution.crypto_bracket_fields import crypto_horizon_bucket

        class _Sig:
            contract_id = "KXBTC-26SEP1717-T65750"  # Sep 17 2026 17:00 ET = 21:00Z
            created_at = datetime(2026, 9, 17, 19, 0, tzinfo=UTC)  # 2h before

        assert crypto_horizon_bucket(_Sig()) == "1-4h"


class TestEveningExpiryUtcRollover:
    """The ET→UTC expiry conversion must carry the DATE (2026-07-14 fix).

    The old `(hour_et - offset) % 24` wrapped the hour while keeping the ET date,
    so an ET-evening event (e.g. 20:00 ET = next-day 00:00 UTC) stamped an expiry
    24h EARLY — making it look expired all day (tte=0 → degenerate 0.5 partitions).
    Same bug class as the MLB parser ET fix.
    """

    def test_edt_evening_event_rolls_to_next_utc_day(self, parser):
        e = parser.parse_expiry_fields("KXETH-26JUL1420-B1820")  # Jul 14 20:00 EDT
        assert (e["expiry_year"], e["expiry_month"], e["expiry_day"]) == (2026, 7, 15)
        assert (e["expiry_hour_utc"], e["expiry_minute_utc"]) == (0, 0)

    def test_est_evening_event_rolls_to_next_utc_day(self, parser):
        e = parser.parse_expiry_fields("KXBTC-26JAN1420-T64000")  # Jan 14 20:00 EST
        assert (e["expiry_year"], e["expiry_month"], e["expiry_day"]) == (2026, 1, 15)
        assert e["expiry_hour_utc"] == 1

    def test_morning_event_does_not_roll(self, parser):
        e = parser.parse_expiry_fields("KXETH-26JUL1410-B1820")  # Jul 14 10:00 ET
        assert (e["expiry_year"], e["expiry_month"], e["expiry_day"]) == (2026, 7, 14)
        assert e["expiry_hour_utc"] == 14

    def test_evening_event_tte_is_positive_before_settle(self, parser):
        # The consumer-level consequence: _time_to_expiry must be > 0 for a live
        # evening event (was 0.0 — "expired all day" — under the wrap bug).
        from datetime import UTC, datetime
        from unittest.mock import patch

        from sibyl.domains.crypto.model import CryptoPredictionModel

        meta = parser.parse_from_market(
            {
                "ticker": "KXETH-26JUL1420-B1820",
                "strike_type": "between",
                "floor_strike": 1810,
                "cap_strike": 1829.99,
            }
        )
        assert meta is not None
        m = CryptoPredictionModel()
        fake_now = datetime(2026, 7, 14, 23, 40, tzinfo=UTC)  # 20 min before settle

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now if tz else fake_now.replace(tzinfo=None)

        with patch("sibyl.domains.crypto.model.datetime", _FrozenDT):
            tte = m._time_to_expiry(meta)
        assert tte > 0  # ~20 minutes, NOT "expired"
        assert tte == pytest.approx(20 / 60 / 24 / 365.25, rel=0.05)


class TestAssetAndStrikeLabels:
    """The ticker-string facts that ARE real, via the label-only accessor."""

    def test_btcd_normalizes_to_btc(self, parser):
        fields = parser.parse_expiry_fields("KXBTCD-260430-T100000")
        assert fields["asset"] == "BTC"

    def test_eth(self, parser):
        fields = parser.parse_expiry_fields("KXETH-260215-B2500")
        assert fields["asset"] == "ETH"
        assert fields["strike"] == 2500

    def test_decimal_strike(self, parser):
        fields = parser.parse_expiry_fields("KXBTC-26FEB1617-T79749.99")
        assert fields["strike"] == 79749.99

    def test_different_months(self, parser):
        for month, num in [("JAN", 1), ("MAR", 3), ("JUN", 6), ("DEC", 12)]:
            fields = parser.parse_expiry_fields(f"KXBTC-26{month}0117-T50000")
            assert fields["expiry_month"] == num

    def test_generic_fallback_has_no_expiry_and_no_direction(self, parser):
        fields = parser.parse_expiry_fields("KXBTC-WEEKLY-2026-05")
        assert fields is not None
        assert fields["asset"] == "BTC"
        assert fields["suffix"] == "WEEKLY-2026-05"
        assert "direction" not in fields
        assert "expiry_year" not in fields
