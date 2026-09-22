"""Tests for the live Kalshi crypto bracket scanner."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.bracket_scan import (
    clear_scanned_markets,
    get_scanned_market,
    register_scanned_markets,
    scan_and_register_sync,
    scan_crypto_bracket_markets,
    scan_crypto_bracket_markets_sync,
    scanned_event_ladder,
    select_event_ladder,
)


class TestScannedMarketCache:
    def test_register_get_clear(self):
        clear_scanned_markets()
        try:
            register_scanned_markets(
                [
                    {
                        "ticker": "KXBTC-X-B100",
                        "strike_type": "between",
                        "floor_strike": 90,
                        "cap_strike": 110,
                    },
                    {"ticker": "KXBTC-X-T200", "strike_type": "greater", "floor_strike": 200},
                ]
            )
            assert get_scanned_market("KXBTC-X-B100")["strike_type"] == "between"
            assert get_scanned_market("KXBTC-X-T200")["floor_strike"] == 200
            assert get_scanned_market("KXBTC-UNKNOWN") is None
            clear_scanned_markets()
            assert get_scanned_market("KXBTC-X-B100") is None
        finally:
            clear_scanned_markets()

    def test_register_replaces_by_default(self):
        clear_scanned_markets()
        try:
            register_scanned_markets(
                [{"ticker": "A", "strike_type": "between", "floor_strike": 1, "cap_strike": 2}]
            )
            register_scanned_markets(
                [{"ticker": "B", "strike_type": "between", "floor_strike": 1, "cap_strike": 2}]
            )
            assert get_scanned_market("A") is None  # replaced
            assert get_scanned_market("B") is not None
        finally:
            clear_scanned_markets()

    def test_register_skips_geometryless(self):
        clear_scanned_markets()
        try:
            register_scanned_markets([{"ticker": "synthetic", "strike_type": None}])
            assert get_scanned_market("synthetic") is None  # no geometry → not cached
        finally:
            clear_scanned_markets()


def _mkt(ticker, event, stype, floor=None, cap=None, expiry="2026-06-02T21:00:00Z", status="open"):
    return {
        "ticker": ticker,
        "event_ticker": event,
        "strike_type": stype,
        "floor_strike": floor,
        "cap_strike": cap,
        "expiry": expiry,
        "status": status,
    }


def _ladder(event="KXBTC-26JUN0213", expiry="2026-06-02T21:00:00Z", status="open"):
    # one event: less tail, 5 between brackets [floor..], greater tail
    ms = [_mkt(f"{event}-T63200", event, "less", None, 63200, expiry, status)]
    for lo in range(63200, 63700, 100):
        ms.append(_mkt(f"{event}-B{lo + 50}", event, "between", lo, lo + 99.99, expiry, status))
    ms.append(_mkt(f"{event}-T63699.99", event, "greater", 63699.99, None, expiry, status))
    return ms


class TestSelectEventLadder:
    def test_keeps_tails_and_caps_between_nearest_spot(self):
        ladder = _ladder()
        spot = 63450.0  # near the middle bracket
        sel = select_event_ladder(ladder, spot, cap_between=2)
        types = [m["strike_type"] for m in sel]
        assert types.count("greater") == 1
        assert types.count("less") == 1
        assert types.count("between") == 2  # capped
        # the two between kept are nearest spot (63450) → mids 63449.995, 63549.995
        betw = [m for m in sel if m["strike_type"] == "between"]
        mids = sorted((m["floor_strike"] + m["cap_strike"]) / 2 for m in betw)
        assert abs(mids[0] - 63450) < 60

    def test_picks_soonest_expiring_event(self):
        near = _ladder("KXBTC-26JUN0213", "2026-06-02T21:00:00Z")
        far = _ladder("KXBTC-26JUN0913", "2026-06-09T21:00:00Z")
        sel = select_event_ladder(near + far, 63450.0, cap_between=3)
        assert {m["event_ticker"] for m in sel} == {"KXBTC-26JUN0213"}

    def test_no_spot_deterministic_floor_order(self):
        sel = select_event_ladder(_ladder(), None, cap_between=2)
        betw = [m for m in sel if m["strike_type"] == "between"]
        floors = [m["floor_strike"] for m in betw]
        assert floors == sorted(floors)

    def test_empty_when_no_bracket_markets(self):
        binary = [{"ticker": "KXNHLGAME-X", "event_ticker": "E", "strike_type": None}]
        assert select_event_ladder(binary, 100.0) == []


class _FakeClient:
    """Models the venue's listing endpoint, not just its shape.

    Kalshi filters server-side ONLY when a ``status`` is sent, and the real
    ``KalshiClient.get_markets`` defaults ``status=None`` and sends it only
    ``if status``. This fake defaults the same way and honours the filter. The
    old fake declared ``status="open"`` and never read it — so a scanner that
    stopped sending the filter would still have been handed an open-only list
    by the fixture, and nothing could tell the two apart (#2301 item 2).
    """

    def __init__(self, by_series, fail=()):
        self._by_series = by_series
        self._fail = set(fail)
        self.closed = False

    async def get_markets(self, *, series_ticker, status=None):
        if series_ticker in self._fail:
            raise RuntimeError("kalshi down")
        listed = self._by_series.get(series_ticker, [])
        if status:
            return [m for m in listed if m.get("status") == status]
        return list(listed)

    async def close(self):
        self.closed = True


class TestScan:
    @pytest.mark.asyncio
    async def test_scans_each_asset_series(self):
        client = _FakeClient(
            {
                "KXBTC": _ladder("KXBTC-26JUN0213"),
                "KXETH": _ladder("KXETH-26JUN0213"),
            }
        )
        out = await scan_crypto_bracket_markets(
            client, ("BTC", "ETH"), {"BTC": 63450.0, "ETH": 2000.0}, cap_between=2
        )
        events = {m["event_ticker"] for m in out}
        assert events == {"KXBTC-26JUN0213", "KXETH-26JUN0213"}
        # 2 tails + 2 between per asset = 8 total
        assert len(out) == 8

    @pytest.mark.asyncio
    async def test_one_series_down_does_not_blank_scan(self):
        client = _FakeClient({"KXETH": _ladder("KXETH-26JUN0213")}, fail=("KXBTC",))
        out = await scan_crypto_bracket_markets(
            client, ("BTC", "ETH"), {"ETH": 2000.0}, cap_between=2
        )
        # BTC failed but ETH still returned
        assert {m["event_ticker"] for m in out} == {"KXETH-26JUN0213"}

    @pytest.mark.asyncio
    async def test_all_down_returns_empty(self):
        client = _FakeClient({}, fail=("KXBTC", "KXETH"))
        out = await scan_crypto_bracket_markets(client, ("BTC", "ETH"), {})
        assert out == []

    @pytest.mark.asyncio
    async def test_default_does_not_touch_scoring_cache(self):
        # Without register_full the scan is pure — it never mutates the global
        # scoring cache (that stays the caller's job).
        clear_scanned_markets()
        try:
            client = _FakeClient({"KXBTC": _ladder("KXBTC-26JUN0213")})
            await scan_crypto_bracket_markets(client, ("BTC",), {"BTC": 63450.0}, cap_between=2)
            assert scanned_event_ladder("KXBTC-26JUN0213") == []  # cache untouched
        finally:
            clear_scanned_markets()

    @pytest.mark.asyncio
    async def test_register_full_publishes_all_events_but_trades_only_soonest(self):
        # P1a wiring: the RETURNED ladder is the capped soonest event (for trading),
        # but register_full=True must publish EVERY open event's full ladder into the
        # scoring cache — so a NON-soonest event still scores coherently. This is the
        # bug the fix closes: select_event_ladder drops all but the soonest, which
        # starved every other open event of the coherent-partition path.
        clear_scanned_markets()
        try:
            near = _ladder("KXBTC-26JUN0213", "2026-06-02T21:00:00Z")
            far = _ladder("KXBTC-26JUN0913", "2026-06-09T21:00:00Z")
            client = _FakeClient({"KXBTC": near + far})
            out = await scan_crypto_bracket_markets(
                client, ("BTC",), {"BTC": 63450.0}, cap_between=2, register_full=True
            )
            # TRADED ladder: soonest event only, capped.
            assert {m["event_ticker"] for m in out} == {"KXBTC-26JUN0213"}
            assert len(out) == 4  # 2 tails + 2 capped betweens
            # SCORING cache: BOTH events present, FULL (uncapped) ladders — the
            # non-soonest event can now be scored coherently.
            near_cached = scanned_event_ladder("KXBTC-26JUN0213")
            far_cached = scanned_event_ladder("KXBTC-26JUN0913")
            assert len(near_cached) == len(near)  # full ladder, not the 4-market cap
            assert len(far_cached) == len(far)  # the previously-starved event
        finally:
            clear_scanned_markets()

    @pytest.mark.asyncio
    async def test_register_full_preserves_cache_on_total_scan_failure(self):
        # A transient total scan failure (every series errors) must NOT wipe the
        # scoring cache — an empty replace would starve predict_full's coherent
        # path. Preserve the last good geometry snapshot instead.
        clear_scanned_markets()
        try:
            register_scanned_markets(_ladder("KXBTC-26JUN0213"))  # last good snapshot
            before = scanned_event_ladder("KXBTC-26JUN0213")
            assert before  # cache is populated
            client = _FakeClient({}, fail=("KXBTC",))  # every series down
            out = await scan_crypto_bracket_markets(
                client, ("BTC",), {"BTC": 63450.0}, register_full=True
            )
            assert out == []  # nothing traded
            after = scanned_event_ladder("KXBTC-26JUN0213")
            assert len(after) == len(before)  # cache PRESERVED, not wiped
        finally:
            clear_scanned_markets()

    @pytest.mark.asyncio
    async def test_settled_events_are_excluded_by_the_status_filter(self):
        """The venue still lists settled markets; only ``status="open"`` keeps them out.

        Two readings: "the scan asks the venue for open markets" versus "the
        scan takes whatever the venue lists". The input that separates them is
        a SETTLED event whose expiry is EARLIER than the open one's —
        ``select_event_ladder`` keeps the soonest expiry, so without the filter
        the traded ladder is a long-dead event, and the scoring cache carries
        its geometry too.
        """
        clear_scanned_markets()
        try:
            settled = _ladder("KXBTC-26MAY0113", "2026-05-01T21:00:00Z", status="settled")
            live = _ladder("KXBTC-26JUN0213", "2026-06-02T21:00:00Z")
            client = _FakeClient({"KXBTC": settled + live})
            out = await scan_crypto_bracket_markets(
                client, ("BTC",), {"BTC": 63450.0}, cap_between=2, register_full=True
            )
            assert {m["event_ticker"] for m in out} == {"KXBTC-26JUN0213"}
            assert scanned_event_ladder("KXBTC-26MAY0113") == []
            assert len(scanned_event_ladder("KXBTC-26JUN0213")) == len(live)
        finally:
            clear_scanned_markets()

    @pytest.mark.asyncio
    async def test_register_full_ages_out_an_event_the_venue_no_longer_lists(self):
        """The scoring cache is the LATEST scan, not the union of every scan.

        Two readings: replace (an event that left Kalshi's open set leaves the
        cache) versus accumulate (it keeps its last-seen geometry and quote
        forever). The separating input is two consecutive scans where the
        second no longer lists the first's event — which is what settlement
        looks like from the scanner. Every other ``register_full`` test starts
        from an empty cache and scans once, so growth and replacement were
        indistinguishable (#2301 item 3).
        """
        clear_scanned_markets()
        try:
            near = _ladder("KXBTC-26JUN0213", "2026-06-02T21:00:00Z")
            far = _ladder("KXBTC-26JUN0913", "2026-06-09T21:00:00Z")
            await scan_crypto_bracket_markets(
                _FakeClient({"KXBTC": near + far}), ("BTC",), {"BTC": 63450.0}, register_full=True
            )
            assert scanned_event_ladder("KXBTC-26JUN0213")
            # The near event settles and rotates out of the venue's open set.
            await scan_crypto_bracket_markets(
                _FakeClient({"KXBTC": far}), ("BTC",), {"BTC": 63450.0}, register_full=True
            )
            assert scanned_event_ladder("KXBTC-26JUN0213") == [], (
                "a settled event must age out of the scoring cache on the next refresh"
            )
            assert len(scanned_event_ladder("KXBTC-26JUN0913")) == len(far)
        finally:
            clear_scanned_markets()


class TestScanAndRegisterSync:
    """``scan_and_register_sync`` had no test at all (#2301 item 4).

    It is the production LiveTrader contract source: the ids it RETURNS are
    traded, the cache it leaves behind is what the coherent-partition model
    reads. These read the CACHE, not the return value — the mutation they exist
    to kill (re-registering the capped trade ladder after the scan) leaves the
    return value identical and silently shrinks the cache to one event.
    """

    @staticmethod
    def _patch_venue(monkeypatch, client):
        from types import SimpleNamespace

        import sibyl.exchanges.kalshi.auth as auth_mod
        import sibyl.exchanges.kalshi.client as client_mod

        monkeypatch.setattr(auth_mod, "KalshiAuth", SimpleNamespace(from_env=lambda: object()))
        monkeypatch.setattr(client_mod, "KalshiClient", lambda **_kw: client)

    def test_returns_the_capped_trade_ladder_and_registers_every_open_event(self, monkeypatch):
        clear_scanned_markets()
        try:
            near = _ladder("KXBTC-26JUN0213", "2026-06-02T21:00:00Z")
            far = _ladder("KXBTC-26JUN0913", "2026-06-09T21:00:00Z")
            client = _FakeClient({"KXBTC": near + far})
            self._patch_venue(monkeypatch, client)

            ids = scan_and_register_sync(("BTC",), {"BTC": 63450.0}, cap_between=2)

            # TRADED: the soonest event only, capped to 2 tails + 2 betweens.
            assert len(ids) == 4
            assert all(i.startswith("KXBTC-26JUN0213-") for i in ids)
            # SCORED: both events, FULL ladders — the cache is not the trade ladder.
            assert len(scanned_event_ladder("KXBTC-26JUN0213")) == len(near)
            assert len(scanned_event_ladder("KXBTC-26JUN0913")) == len(far)
            assert client.closed is True
        finally:
            clear_scanned_markets()

    def test_a_failed_scan_returns_empty_and_leaves_the_cache_alone(self, monkeypatch):
        """The caller falls back to synthetic tickers on ``[]``; the last good
        geometry must survive so the model keeps scoring still-open events."""
        from types import SimpleNamespace

        import sibyl.exchanges.kalshi.auth as auth_mod

        clear_scanned_markets()
        try:
            register_scanned_markets(_ladder("KXBTC-26JUN0213"))
            before = len(scanned_event_ladder("KXBTC-26JUN0213"))

            def _no_credentials():
                raise RuntimeError("no Kalshi credentials in this environment")

            monkeypatch.setattr(auth_mod, "KalshiAuth", SimpleNamespace(from_env=_no_credentials))
            assert scan_and_register_sync(("BTC",), {"BTC": 63450.0}) == []
            assert len(scanned_event_ladder("KXBTC-26JUN0213")) == before
        finally:
            clear_scanned_markets()


class TestScanSync:
    def test_sync_wrapper_closes_client_in_loop(self):
        # The sync wrapper runs asyncio.run() once per cohort cycle. It MUST close
        # the client's httpx pool WITHIN that loop — otherwise the pool's HTTP/2
        # keep-alive connections finalize against the now-closed loop on the next
        # cycle, raising "RuntimeError: Event loop is closed" (2652/day on gmk).
        client = _FakeClient({"KXBTC": _ladder("KXBTC-26JUN0213")})
        out = scan_crypto_bracket_markets_sync(client, ("BTC",), {"BTC": 63450.0}, cap_between=2)
        assert out  # the scan still returns markets
        assert client.closed is True  # ...and the client was closed in-loop

    def test_sync_wrapper_closes_client_even_on_scan_error(self):
        client = _FakeClient({}, fail=("KXBTC",))  # series scan raises → empty out
        out = scan_crypto_bracket_markets_sync(client, ("BTC",), {"BTC": 1.0})
        assert out == []
        assert client.closed is True  # closed even when the scan yields nothing
