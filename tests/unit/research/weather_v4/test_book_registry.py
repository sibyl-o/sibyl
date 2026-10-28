"""The recorder series registry and its venue-geometry checks, offline.

FIXTURE PROVENANCE (no venue field is invented; only field names the venue's market object
carries are used):
- The KXBTC ladder is built from the venue objects quoted in ``execution/price_feed.py``
  (``KXBTC-26SEP2115``): the less tail ``T70700`` with ``cap_strike`` 70700, the band
  ``B70750`` = [70700, 70799.99], and the greater tail ``T89299.99`` with ``floor_strike``
  89299.99. 70700..89299.99 in $100 bands is 186 bands + 2 tails = 188 rungs, the ledger's
  KXBTC median (scope §1b). ``rules_primary`` follows the BTC text quoted in
  ``domains/crypto/expiry.py``; ``close_time`` / ``expected_expiration_time`` follow its
  21:00Z / 21:05Z pair.
- The KXETH ladder is KXETH-SHAPED: 300 rungs (scope §1b) with the same field set and tick
  0.01. Its $20 band width is [UNVERIFIED] (no captured KXETH between object); the check
  never reads a width.
- The weather object is the venue's real bytes:
  ``tests/fixtures/kalshi/venue_20261002T211721Z/markets_open_kxhighny.json``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from sibyl.research.weather_v4 import book_registry as bk
from sibyl.research.weather_v4.book_recorder import ConfigError
from sibyl.research.weather_v4.stations import STATIONS

VENUE_KXHIGHNY = (
    Path(__file__).resolve().parents[3]
    / "fixtures" / "kalshi" / "venue_20261002T211721Z" / "markets_open_kxhighny.json"
)  # fmt: skip
BTC_RULE = (
    "If the simple average of the sixty seconds of CF Benchmarks' Bitcoin Real-Time Index "
    "(BRTI) before 5 PM EDT is {what} at 5 PM EDT on Sep 21, 2026, then the market resolves "
    "to Yes."
)


def _market(event, ticker, kind, floor=None, cap=None, bid=None):
    m = {
        "ticker": ticker,
        "event_ticker": event,
        "strike_type": kind,
        "rules_primary": BTC_RULE.format(what=kind),
        "close_time": "2026-09-21T19:00:00Z",
        "expected_expiration_time": "2026-09-21T19:05:00Z",
        "status": "active",
    }
    if floor is not None:
        m["floor_strike"] = floor
    if cap is not None:
        m["cap_strike"] = cap
    if bid is not None:
        m["yes_bid_dollars"] = bid
    return m


def btc_ladder(event="KXBTC-26SEP2115"):
    rungs = [_market(event, f"{event}-T70700", "less", cap=70700)]
    for lo in range(70700, 89300, 100):
        rungs.append(
            _market(event, f"{event}-B{lo + 50}", "between", floor=lo, cap=round(lo + 99.99, 2))
        )
    rungs.append(_market(event, f"{event}-T89299.99", "greater", floor=89299.99))
    return rungs


def eth_ladder(event="KXETH-26SEP2115"):
    rungs = [_market(event, f"{event}-T1000", "less", cap=1000)]
    for i in range(298):
        lo = 1000 + 20 * i
        rungs.append(
            _market(event, f"{event}-B{lo + 10}", "between", floor=lo, cap=round(lo + 19.99, 2))
        )
    rungs.append(_market(event, f"{event}-T{1000 + 20 * 298 - 0.01:.2f}", "greater",
                         floor=round(1000 + 20 * 298 - 0.01, 2)))  # fmt: skip
    return rungs


TICK = Decimal("0.01")


# ── the registry (G1) ────────────────────────────────────────────────────────────────────


def test_the_registry_holds_the_weather_and_crypto_recorders():
    reg = bk.load_registry()
    assert set(reg) == {"weather", "crypto"}
    w, c = reg["weather"], reg["crypto"]
    assert [s.series for s in w.series] == [s.series for s in STATIONS]  # same order: same GETs
    assert all(s.enabled and s.cadence == "daily" and s.domain == "weather" for s in w.series)
    assert (w.discovery, w.qa, w.page_limit, w.daily_byte_cap, w.flush_rows) == (
        "legacy", "rotation", 200, 0, 0,
    )  # fmt: skip
    assert w.max_resubscribes_per_hour == 20 and w.max_rolls_per_series_hour == 0
    assert w.max_relists_per_series_hour == 0
    assert (c.max_rolls_per_series_hour, c.max_relists_per_series_hour) == (2, 4)
    assert w.root == Path("/home/sibyl/sibyl/data/v4_forward/kalshi_book")
    assert [s.series for s in c.enabled_series] == ["KXBTC", "KXETH"]
    assert {s.series: s.enabled for s in c.series}["KXSOL"] is False
    assert c.root == Path("/home/sibyl/sibyl/data/crypto_forward/kalshi_book")
    assert c.cadence == "hourly_et" and c.discovery == "verified" and c.qa == "touch"
    assert c.daily_byte_cap == 3_000_000_000 and c.flush_rows > 0
    assert w.peer_units == (c.unit,) and c.peer_units == (w.unit,)  # each reads the other
    # tau 10-24: ASYMMETRIC. Weather (the only live data) stops only on crypto's auth/limit;
    # crypto yields to ANY weather stop and holds its REST while weather's is suspended.
    assert (w.peer_policy, c.peer_policy) == ("auth_only", "yield")
    assert all(s.geometry == "partition" for s in (*w.series, *c.series))


def test_enable_series_turns_on_sol_only_when_asked():
    assert "KXSOL" not in [s.series for s in bk.load_profile("crypto").enabled_series]
    on = bk.load_profile("crypto", enable=["KXSOL"])
    assert [s.series for s in on.enabled_series] == ["KXBTC", "KXETH", "KXSOL"]
    with pytest.raises(ConfigError, match="KXDOGE"):
        bk.load_profile("crypto", enable=["KXDOGE"])
    with pytest.raises(ConfigError, match="no recorder"):
        bk.load_profile("nope")


def _write(tmp_path, text):
    p = tmp_path / "r.toml"
    p.write_text(text)
    return p


@pytest.mark.parametrize(
    "edit, match",
    [
        (('cadence = "hourly_et"', 'cadence = "minutely"'), "cadence"),
        (('geometry = "partition"', 'geometry = "scalar"'), "geometry"),
        (('qa = "touch"', 'qa = "random"'), "qa"),
        (('label = "crypto-forward"', 'label = "other"'), "label"),
        (("max_pages = 10", "max_pages = 0"), "max_pages"),
        (('strike_tick = "0.01"', 'strike_tick = "-1"'), "strike_tick"),
        (("enabled = true", "enabled = 1"), "enabled"),
        (("flush_rows = 200000", "flush_rows = 200000\nsurprise = 1"), "unknown keys"),
        (('peer_policy = "yield"', 'peer_policy = "symmetric"'), "peer_policy"),
        (('peer_policy = "yield"\n', ""), "peer_policy"),
        (("max_relists_per_series_hour = 4\n", ""), "max_relists_per_series_hour"),
        (("max_relists_per_series_hour = 4", 'max_relists_per_series_hour = "4"'), "wrong type"),
        (("max_relists_per_series_hour = 4", "max_relists_per_series_hour = -1"), ">= 0"),
        (("max_rolls_per_series_hour = 2", "max_rolls_per_series_hour = -1"), ">= 0"),
    ],
)
def test_a_bad_registry_fails_closed(tmp_path, edit, match):
    text = bk.REGISTRY_PATH.read_text().replace(*edit, 1)
    with pytest.raises(ConfigError, match=match):
        bk.load_registry(_write(tmp_path, text))


#: a bad key in the CRYPTO table only (``qa = "touch"`` appears only under [recorders.crypto])
_CRYPTO_ONLY_BAD = ('qa = "touch"', 'qa = "random"')


def test_a_bad_crypto_entry_does_not_stop_weather_but_stops_crypto(tmp_path):
    """Review 2, finding 1a: a recorder validates only its OWN profile. A bad crypto entry is
    logged and ignored by weather (the only live data; RestartPreventExitStatus=2 would keep
    it down), and still fails the crypto profile closed."""
    text = bk.REGISTRY_PATH.read_text()
    assert text.count(_CRYPTO_ONLY_BAD[0]) == 1
    path = _write(tmp_path, text.replace(*_CRYPTO_ONLY_BAD, 1))
    warned: list[str] = []
    weather = bk.load_profile("weather", path, warn=warned.append)
    assert weather == bk.load_profile("weather")
    assert len(warned) == 1 and "'crypto'" in warned[0] and "qa" in warned[0], warned
    with pytest.raises(ConfigError, match="qa"):
        bk.load_profile("crypto", path, warn=warned.append)
    with pytest.raises(ConfigError, match="qa"):
        bk.load_registry(path)  # the whole-registry read stays strict
    # a bad WEATHER entry is the weather profile's own error: it still fails closed
    assert text.count('qa = "rotation"') == 1
    bad_w = _write(tmp_path, text.replace('qa = "rotation"', 'qa = "random"', 1))
    with pytest.raises(ConfigError, match="qa"):
        bk.load_profile("weather", bad_w)
    assert bk.load_profile("crypto", bad_w, warn=warned.append).name == "crypto"


def test_a_clean_registry_warns_nothing():
    warned: list[str] = []
    for name in ("weather", "crypto"):
        bk.load_profile(name, warn=warned.append)
    assert warned == []


def test_a_non_table_profile_is_ignored_by_the_others_and_never_a_crash(tmp_path):
    text = bk.REGISTRY_PATH.read_text()
    path = _write(
        tmp_path,
        text.replace("[recorders.weather]", "[recorders]\nbroken = 5\n\n[recorders.weather]", 1),
    )
    warned: list[str] = []
    assert bk.load_profile("weather", path, warn=warned.append).name == "weather"
    assert any("'broken'" in w for w in warned), warned
    with pytest.raises(ConfigError, match="broken"):
        bk.load_profile("broken", path)


def test_two_profiles_sharing_a_unit_still_fail_the_profile_closed(tmp_path):
    text = bk.REGISTRY_PATH.read_text()
    path = _write(
        tmp_path,
        text.replace('unit = "sibyl-crypto-kalshi-book-recorder"',
                     'unit = "sibyl-v4-kalshi-book-recorder"', 1)
        .replace('peer_units = ["sibyl-v4-kalshi-book-recorder"]',
                 'peer_units = ["sibyl-x"]', 1),
    )  # fmt: skip
    with pytest.raises(ConfigError, match="share a unit"):
        bk.load_profile("weather", path)


def test_an_unreadable_registry_fails_closed(tmp_path):
    with pytest.raises(ConfigError, match="unreadable"):
        bk.load_registry(tmp_path / "missing.toml")
    with pytest.raises(ConfigError, match="unreadable"):
        bk.load_registry(_write(tmp_path, "[[[ not toml"))


# ── the partition check (G3) ─────────────────────────────────────────────────────────────


def test_the_btc_ladder_from_the_venues_quoted_objects_is_a_partition():
    rungs = btc_ladder()
    assert len(rungs) == 188
    got = bk.check_partition("KXBTC-26SEP2115", rungs, TICK)
    assert got.ok, got.reason
    assert got.tickers[0] == "KXBTC-26SEP2115-T70700"
    assert got.tickers[1] == "KXBTC-26SEP2115-B70750"
    assert got.tickers[-1] == "KXBTC-26SEP2115-T89299.99"


def test_a_300_rung_eth_shaped_ladder_is_a_partition():
    rungs = eth_ladder()
    assert len(rungs) == 300
    assert bk.check_partition("KXETH-26SEP2115", rungs, TICK).ok


def test_order_in_the_listing_does_not_matter():
    rungs = btc_ladder()[::-1]
    assert bk.check_partition("KXBTC-26SEP2115", rungs, TICK).ok


def _fails(rungs, match, event="KXBTC-26SEP2115", tick=TICK):
    got = bk.check_partition(event, rungs, tick)
    assert not got.ok
    assert match in got.reason, got.reason
    return got


def test_a_missing_band_is_a_gap():
    rungs = btc_ladder()
    del rungs[50]
    _fails(rungs, "gap")


def test_a_band_reaching_into_its_neighbour_is_an_overlap():
    rungs = btc_ladder()
    rungs[50]["floor_strike"] = rungs[49]["cap_strike"]  # shares the lower band's cap
    _fails(rungs, "overlap")


def test_a_band_off_the_tick_grid_is_a_gap():
    rungs = btc_ladder()
    rungs[50]["floor_strike"] = round(rungs[49]["cap_strike"] + 0.02, 2)  # skips one cent
    _fails(rungs, "gap")


def test_a_missing_less_tail():
    _fails(btc_ladder()[1:], "0 less tails")


def test_a_missing_greater_tail():
    _fails(btc_ladder()[:-1], "0 greater tails")


def test_two_less_tails():
    rungs = btc_ladder()
    rungs.append(_market("KXBTC-26SEP2115", "KXBTC-26SEP2115-T60000", "less", cap=60000))
    _fails(rungs, "2 less tails")


def test_two_greater_tails():
    rungs = btc_ladder()
    rungs.append(_market("KXBTC-26SEP2115", "KXBTC-26SEP2115-T99999", "greater", floor=99999))
    _fails(rungs, "2 greater tails")


@pytest.mark.parametrize("kind", ["greater_or_equal", "less_or_equal", "custom", None])
def test_a_strike_type_the_geometry_does_not_know(kind):
    # greater_or_equal / less_or_equal are in the venue's vocabulary (execution/price_feed.py)
    rungs = btc_ladder()
    rungs[-1]["strike_type"] = kind
    _fails(rungs, "not in the known geometry")


def test_a_less_tail_ending_below_the_first_band_is_a_gap():
    rungs = btc_ladder()
    rungs[0]["cap_strike"] = 70699.99
    _fails(rungs, "gap")


def test_a_less_tail_past_the_first_band_floor_is_an_overlap():
    rungs = btc_ladder()
    rungs[0]["cap_strike"] = 70700.01
    _fails(rungs, "overlap")


def test_a_greater_tail_starting_above_the_last_cap_is_a_gap():
    rungs = btc_ladder()
    rungs[-1]["floor_strike"] = 89300
    _fails(rungs, "gap")


def test_a_greater_tail_starting_below_the_last_cap_is_an_overlap():
    rungs = btc_ladder()
    rungs[-1]["floor_strike"] = 89299.98
    _fails(rungs, "overlap")


def test_no_band_at_all_is_not_a_partition():
    rungs = [btc_ladder()[0], btc_ladder()[-1]]
    _fails(rungs, "no between")


@pytest.mark.parametrize(
    "mutate, match",
    [
        (lambda r: r[3].pop("floor_strike"), "floor_strike <= cap_strike"),
        (lambda r: r[3].update(floor_strike="abc"), "floor_strike <= cap_strike"),
        (lambda r: r[3].update(floor_strike=True), "floor_strike <= cap_strike"),
        (lambda r: r[3].update(floor_strike=r[3]["cap_strike"] + 1), "floor_strike <= cap_strike"),
        (lambda r: r[0].pop("cap_strike"), "less tail"),
        (lambda r: r[0].update(floor_strike=1), "less tail"),
        (lambda r: r[-1].update(cap_strike=1), "greater tail"),
        (lambda r: r[5].update(event_ticker="KXBTC-26SEP2116"), "another event"),
        (lambda r: r[5].update(ticker=r[6]["ticker"]), "duplicated ticker"),
    ],
)
def test_malformed_venue_fields_fail_closed(mutate, match):
    rungs = btc_ladder()
    mutate(rungs)
    _fails(rungs, match)


def test_the_venues_real_weather_page_follows_the_same_geometry_and_its_truncation_shows():
    page = json.loads(VENUE_KXHIGHNY.read_text())
    assert page["cursor"]  # the venue said there was more: a truncated page
    markets = page["markets"]
    by = {m["strike_type"]: m for m in markets}
    # the real objects: less cap 68, band [74, 75], greater floor 75 == the band's cap
    assert (by["less"]["cap_strike"], by["greater"]["floor_strike"]) == (68, 75)
    assert (by["between"]["floor_strike"], by["between"]["cap_strike"]) == (74, 75)
    got = bk.check_partition("KXHIGHNY-26OCT03", markets, Decimal(1))
    assert not got.ok and "gap" in got.reason  # 68..73 are on the next page: not whole
    # the venue's own fields with the missing rungs filled at tick 1 make a partition
    filled = [*markets]
    for lo in (68, 70, 72):
        filled.append(dict(by["between"], ticker=f"KXHIGHNY-26OCT03-B{lo}.5",
                           floor_strike=lo, cap_strike=lo + 1))  # fmt: skip
    assert bk.check_partition("KXHIGHNY-26OCT03", filled, Decimal(1)).ok


def test_strike_is_exact():
    assert bk.strike(70799.99) == Decimal("70799.99")
    assert bk.strike(70700) == Decimal(70700)
    assert bk.strike(True) is None and bk.strike(None) is None and bk.strike(float("nan")) is None


# ── QA sampling (G6) ─────────────────────────────────────────────────────────────────────


def test_touch_sample_is_the_best_yes_bid_and_its_two_neighbours():
    order = [f"R{i}" for i in range(10)]
    markets = {t: {"yes_bid_dollars": "0.0100"} for t in order}
    markets["R4"]["yes_bid_dollars"] = "0.4500"
    assert bk.touch_sample(order, markets) == ["R3", "R4", "R5"]
    markets["R0"]["yes_bid_dollars"] = "0.9000"
    assert bk.touch_sample(order, markets) == ["R0", "R1"]  # an edge has one neighbour
    assert bk.touch_sample(order, {t: {"yes_bid_dollars": "0.0000"} for t in order}) == []
    assert bk.touch_sample(order, {t: {"yes_bid_dollars": "x"} for t in order}) == []


# ── the schedule (G4) ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "now, nxt",
    [
        (datetime(2026, 10, 24, 14, 0, 0, tzinfo=UTC), datetime(2026, 10, 24, 14, 0, 30, tzinfo=UTC)),
        (datetime(2026, 10, 24, 14, 0, 30, tzinfo=UTC), datetime(2026, 10, 24, 14, 30, 30, tzinfo=UTC)),
        (datetime(2026, 10, 24, 14, 17, 5, tzinfo=UTC), datetime(2026, 10, 24, 14, 30, 30, tzinfo=UTC)),
        (datetime(2026, 10, 24, 14, 59, 59, tzinfo=UTC), datetime(2026, 10, 24, 15, 0, 30, tzinfo=UTC)),
        (datetime(2026, 11, 1, 5, 45, tzinfo=UTC), datetime(2026, 11, 1, 6, 0, 30, tzinfo=UTC)),  # DST end
    ],
)  # fmt: skip
def test_discovery_aligns_to_30_seconds_after_each_et_half_hour(now, nxt):
    assert bk.next_aligned(now) == nxt


# ── the cross-tripwire's line rule (G7) ──────────────────────────────────────────────────


@pytest.mark.parametrize("label", bk.LOG_LABELS)
@pytest.mark.parametrize(
    "line, trips",
    [
        ("STOPPED FOR GOOD: own REST 429 on /trade-api/v2/markets", True),
        ("STOPPED FOR GOOD: own REST 401 on /trade-api/v2/markets", True),
        ("STOPPED FOR GOOD: own REST 403 on /trade-api/v2/markets", True),
        ("STOPPED FOR GOOD: own WS handshake 429", True),
        ("STOPPED FOR GOOD: own WS handshake 401", True),
        ("STOPPED FOR GOOD: own WS handshake 403", True),
        ("STOPPED FOR GOOD: own WS error code 27: Too many requests", True),
        ("STOPPED FOR GOOD: own WS error code 9: Authentication required", True),
        ("STOPPED FOR GOOD: own WS error code 10: x", False),
        ("STOPPED FOR GOOD: own REST 500 on /trade-api/v2/markets", False),
        ("REST suspend (own REST 503); suspensions today 1", False),
        ("REST network error ConnectError on /trade-api/v2/markets", False),
        ("STOPPED FOR GOOD: more than 3 REST suspensions today", False),
        ("STOPPED FOR GOOD: peer recorder x logged venue 429", False),
        ("WS error frame code=5 msg='STOPPED FOR GOOD: own REST 429 on x' sid=1", False),
    ],
)
def test_only_a_peers_own_limit_or_auth_stop_trips(label, line, trips):
    assert (bk.peer_stop(f"{label} recorder: {line}") is not None) is trips


def test_a_line_without_a_recorder_label_never_trips():
    assert bk.peer_stop("STOPPED FOR GOOD: own REST 429 on /x") is None
    assert bk.peer_stop("x v4-forward recorder: STOPPED FOR GOOD: own REST 429 on /x") is None


# the yield policy (tau 10-24): the crypto recorder yields to ANY weather stop for good, and
# holds its REST while weather's REST is suspended. Line formats: the engine's ``run`` logs
# ``<label> recorder: STOPPED FOR GOOD: <why>``; ``transition`` logs
# ``<label> recorder: REST <suspend|extend|resume|stop> (<why>); suspensions today <n>``.


@pytest.mark.parametrize("label", bk.LOG_LABELS)
@pytest.mark.parametrize(
    "line",
    [
        "STOPPED FOR GOOD: own REST 429 on /trade-api/v2/markets",
        "STOPPED FOR GOOD: more than 3 REST suspensions today",
        "STOPPED FOR GOOD: more than 6 reconnects in an hour",
        "STOPPED FOR GOOD: more than 20 resubscribes or snapshot requests in an hour (gap)",
        "STOPPED FOR GOOD: weather-book journals unreadable 3 checks in a row",
        "STOPPED FOR GOOD: own REST 500 on /trade-api/v2/markets",
    ],
)
def test_any_peer_stop_for_good_trips_the_yield_policy(label, line):
    assert bk.peer_any_stop(f"{label} recorder: {line}") is not None


@pytest.mark.parametrize(
    "line",
    [
        "REST suspend (own REST 503); suspensions today 1",
        "REST network error ConnectError on /trade-api/v2/markets",
        "WS dropped: ConnectionClosedError",
        "SERIES STOPPED: KXBTC partition check failed",
        "the final write failed; 3 rows were not written",
        "WS error frame code=5 msg='x recorder: STOPPED FOR GOOD: own REST 500' sid=1",
    ],
)
def test_a_non_stop_line_never_trips_the_yield_policy(line):
    assert bk.peer_any_stop(f"v4-forward recorder: {line}") is None


def test_the_any_stop_rule_is_anchored_too():
    assert bk.peer_any_stop("STOPPED FOR GOOD: more than 6 reconnects in an hour") is None
    assert bk.peer_any_stop("x v4-forward recorder: STOPPED FOR GOOD: own REST 500") is None


@pytest.mark.parametrize(
    "line, change",
    [
        ("REST suspend (1 new book error line(s)); suspensions today 1", "suspend"),
        ("REST extend (2 new book error line(s)); suspensions today 1", "extend"),
        ("REST resume (0 new book error line(s)); suspensions today 1", "resume"),
        ("REST stop (1 new book error line(s)); suspensions today 4", "stop"),
        ("REST suspend (own REST 503); suspensions today 2", "suspend"),
        ("REST network error ConnectError on /trade-api/v2/markets", None),
        ("REST 404 on /trade-api/v2/markets", None),
        ("STOPPED FOR GOOD: more than 3 REST suspensions today", None),
        ("WS error frame code=5 msg='v4-forward recorder: REST suspend (x)' sid=1", None),
    ],
)
def test_a_peer_rest_transition_line(line, change):
    assert bk.peer_rest_change(f"v4-forward recorder: {line}") == change
    assert bk.peer_rest_change(line) is None  # no label: never


# ── the byte cap (G8) ────────────────────────────────────────────────────────────────────


def test_the_byte_cap_stops_at_the_cap_not_below():
    assert bk.over_cap(3_000_000_000, 3_000_000_000) is True
    assert bk.over_cap(3_000_000_001, 3_000_000_000) is True
    assert bk.over_cap(2_999_999_999, 3_000_000_000) is False
    assert bk.over_cap(10**15, 0) is False  # 0 = no cap (the weather profile)


def test_the_venues_real_weather_page_carries_what_tradeable_reads():
    """#2719, reality contact: the weather discovery filter reuses ``tradeable``, so the venue's
    real KXHIGHNY ``status=open`` page must carry ``status`` and a parsable, offset-carrying
    ``close_time``. All three rungs trade at the capture instant and stop AT their close."""
    markets = json.loads(VENUE_KXHIGHNY.read_text())["markets"]
    captured = datetime(2026, 10, 2, 21, 17, 21, tzinfo=UTC)
    assert {(m["status"], m["close_time"]) for m in markets} == {("active", "2026-10-04T05:00:00Z")}
    assert all(bk.tradeable(m, captured) for m in markets)
    close = datetime(2026, 10, 4, 5, tzinfo=UTC)
    assert not any(bk.tradeable(m, close) for m in markets)


@pytest.mark.parametrize("status", [["active"], {"s": "active"}, None, 1, "Active", ""])
def test_a_malformed_status_is_not_tradeable_and_never_raises(status):
    """Fail closed (#2719): an unhashable ``status`` (a JSON list or object) is not tradeable;
    it never raises out of the set membership test."""
    m = {"ticker": "X", "status": status, "close_time": "2026-10-04T05:00:00Z"}
    assert bk.tradeable(m, datetime(2026, 10, 3, tzinfo=UTC)) is False
