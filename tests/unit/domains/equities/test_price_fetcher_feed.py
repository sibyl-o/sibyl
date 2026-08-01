"""Feed-basis tests for :mod:`sibyl.domains.equities.data.price_fetcher`.

Covers the 2026-08-01 data-layer audit finding #7 — the fetcher pinned
``{"feed": "iex"}``, a SINGLE exchange, so stored ``volume``/``vwap`` were
IEX-only rather than the consolidated tape.  Volume came in at 3-8% of true,
with the share varying **2.6x across tickers** (JPM 3.08% .. KO 7.99%): a
constant fraction would cancel in a cross-sectional ranking, a ticker-specific
one does not.

Three properties are pinned here:

1. **The consolidated tape is what we request** (and is the default).
2. **A downgrade back to a single exchange is deliberate and LOUD** — it must be
   asked for explicitly (ctor arg or env var), it is refused if misspelled, and
   it logs a WARNING naming the consequence.  A silent literal flip is exactly
   how the original defect survived six years of history.
3. **A mixed-basis store is detectable** — ``detect_volume_basis_seam`` finds the
   IEX->SIP switchover seam (a sustained ~25x volume level step with a
   CONTINUOUS close), the volume-axis sibling of the price scale seam in
   ``docs/runbooks/price_cache_seam_repair.md``.
"""

from __future__ import annotations

import functools
import inspect
import logging
import os
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pandas as pd
import pytest

from sibyl.domains.equities.data.price_fetcher import (
    DEFAULT_PRICE_FEED,
    FEED_CONSOLIDATED,
    FEED_IEX_SINGLE_EXCHANGE,
    PRICE_FEED_ENV_VAR,
    EquityPriceFetcher,
    detect_volume_basis_seam,
    resolve_price_feed,
    volume_basis_for_feed,
)

_LOGGER_NAME = "sibyl.domains.equities.data.price_fetcher"


def _fetcher(**kwargs) -> EquityPriceFetcher:
    return EquityPriceFetcher(api_key="ak", api_secret="as", **kwargs)


def _ok_response(bars: list[dict] | None = None) -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"bars": bars or [], "next_page_token": None}
    return resp


def _sent_params(fetcher: EquityPriceFetcher) -> dict:
    call = fetcher._alpaca_client.get.call_args
    return call.kwargs.get("params") or call[1].get("params", {})


# ------------------------------------------------------------------ #
#  1. The consolidated tape is what we request                        #
# ------------------------------------------------------------------ #


def _feed_env_absent():
    """Decorator: run the test with ``PRICE_FEED_ENV_VAR`` genuinely UNSET.

    Deliberately NOT ``@patch.dict("os.environ", {}, clear=True)``. That wipes the
    ENTIRE environment for the duration of the test, and any module whose FIRST
    import lands inside that window bakes the cleared values permanently — which is
    exactly the import-time-vs-call-time hazard
    ``tests/unit/domains/nhl/test_db.py::test_default_config`` documents in its own
    comment ("_DEFAULTS are baked at import time from env vars... would diverge if
    some other test mutated env between import and now"). A test that measures the
    system must not be able to break it.

    ``patch.dict`` snapshots and restores the WHOLE mapping on exit even with
    ``clear=False``, so popping the one key inside is safe and says what it means:
    absent, not empty-string. The distinction matters here — ``resolve_price_feed``
    treats both as "unset", and pinning that equivalence is a SEPARATE test
    (``test_empty_env_var_falls_back_to_default``) rather than an assumption baked
    into every other one.
    """

    def deco(fn):
        # Async-aware: a sync wrapper around a coroutine function silently returns
        # the un-awaited coroutine, and `pytest.mark.asyncio` then never runs the
        # body — the test PASSES while asserting nothing. (It surfaced here only
        # because two tests failed loudly first; a green one would have been worse.)
        if inspect.iscoroutinefunction(fn):

            @patch.dict("os.environ", {}, clear=False)
            @functools.wraps(fn)
            async def awrapper(*args, **kwargs):
                os.environ.pop(PRICE_FEED_ENV_VAR, None)
                return await fn(*args, **kwargs)

            return awrapper

        @patch.dict("os.environ", {}, clear=False)
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            os.environ.pop(PRICE_FEED_ENV_VAR, None)
            return fn(*args, **kwargs)

        return wrapper

    return deco


class TestConsolidatedFeedIsDefault:
    def test_default_price_feed_is_the_consolidated_tape(self) -> None:
        """The module default must be the consolidated tape, not one exchange."""
        assert DEFAULT_PRICE_FEED == FEED_CONSOLIDATED
        assert FEED_CONSOLIDATED == "sip"
        assert FEED_IEX_SINGLE_EXCHANGE == "iex"
        assert DEFAULT_PRICE_FEED != FEED_IEX_SINGLE_EXCHANGE

    @_feed_env_absent()
    def test_fetch_daily_requests_consolidated_feed(self) -> None:
        """The OUTGOING request must carry the consolidated feed."""
        import asyncio

        f = _fetcher()
        f._alpaca_client.get = AsyncMock(return_value=_ok_response())
        asyncio.run(f.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2)))

        params = _sent_params(f)
        assert params.get("feed") == FEED_CONSOLIDATED
        assert params.get("feed") == "sip"
        # adjustment is orthogonal but load-bearing — keep it pinned.
        assert params.get("adjustment") == "all"

    @_feed_env_absent()
    def test_default_fetcher_reports_consolidated_volume_basis(self) -> None:
        f = _fetcher()
        assert f.feed == FEED_CONSOLIDATED
        assert f.volume_basis == "consolidated"
        assert volume_basis_for_feed(FEED_CONSOLIDATED) == "consolidated"
        assert volume_basis_for_feed(FEED_IEX_SINGLE_EXCHANGE) == "single_exchange_iex"


# ------------------------------------------------------------------ #
#  2. A downgrade is deliberate and visible                           #
# ------------------------------------------------------------------ #


class TestFeedChoiceIsExplicit:
    @_feed_env_absent()
    def test_explicit_ctor_arg_selects_feed(self) -> None:
        f = _fetcher(feed=FEED_IEX_SINGLE_EXCHANGE)
        assert f.feed == FEED_IEX_SINGLE_EXCHANGE
        assert f.volume_basis == "single_exchange_iex"

    @patch.dict("os.environ", {PRICE_FEED_ENV_VAR: "iex"}, clear=False)
    def test_env_var_overrides_default(self) -> None:
        """A downgrade is possible WITHOUT a code change — but only on purpose."""
        assert PRICE_FEED_ENV_VAR == "SIBYL_EQUITY_PRICE_FEED"
        f = _fetcher()
        assert f.feed == FEED_IEX_SINGLE_EXCHANGE

    @patch.dict("os.environ", {PRICE_FEED_ENV_VAR: "iex"}, clear=False)
    def test_explicit_arg_beats_env_var(self) -> None:
        f = _fetcher(feed=FEED_CONSOLIDATED)
        assert f.feed == FEED_CONSOLIDATED

    @patch.dict("os.environ", {PRICE_FEED_ENV_VAR: "  SIP \n"}, clear=False)
    def test_env_var_is_normalized(self) -> None:
        assert resolve_price_feed() == FEED_CONSOLIDATED

    @patch.dict("os.environ", {PRICE_FEED_ENV_VAR: ""}, clear=False)
    def test_empty_env_var_falls_back_to_default(self) -> None:
        assert resolve_price_feed() == DEFAULT_PRICE_FEED

    @_feed_env_absent()
    def test_unknown_feed_is_refused(self) -> None:
        """Fail closed: a typo must not silently degrade to a partial tape."""
        with pytest.raises(ValueError, match="Unknown equity price feed"):
            resolve_price_feed("iexx")
        with pytest.raises(ValueError, match="Unknown equity price feed"):
            _fetcher(feed="consolidated")

    @patch.dict("os.environ", {PRICE_FEED_ENV_VAR: "nasdaq"}, clear=False)
    def test_unknown_feed_in_env_is_refused(self) -> None:
        with pytest.raises(ValueError, match=PRICE_FEED_ENV_VAR):
            resolve_price_feed()


class TestDowngradeIsLoud:
    @_feed_env_absent()
    def test_single_exchange_feed_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            _fetcher(feed=FEED_IEX_SINGLE_EXCHANGE)

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, "a single-exchange downgrade must log at WARNING or above"
        text = " ".join(r.getMessage() for r in warnings)
        assert "iex" in text.lower()
        assert "consolidated" in text.lower()

    @_feed_env_absent()
    def test_consolidated_feed_does_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            _fetcher()
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


class TestEntitlementFailureIsLoud:
    """SIP needs a paid Alpaca data plan; IEX does not.

    A 403/422 on every ticker is a feed-wide entitlement outage, not a
    per-ticker miss.  The pre-existing handler logged it at WARNING and returned
    empty, which in an ingest loop reads as "no new bars" — a silent, total data
    outage.  Mirrors ``monitoring/feed_health.py``'s language.
    """

    @pytest.mark.asyncio
    @_feed_env_absent()
    async def test_subscription_error_logs_error_with_entitlement_hint(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        f = _fetcher()
        request = httpx.Request("GET", "https://data.alpaca.markets/v2/stocks/AAPL/bars")
        response = httpx.Response(403, request=request, text="subscription does not permit")
        f._alpaca_client.get = AsyncMock(
            side_effect=httpx.HTTPStatusError("403", request=request, response=response),
        )

        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            df = await f.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))

        assert df.empty
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors, "an entitlement failure must log at ERROR, not WARNING"
        assert "entitlement" in " ".join(r.getMessage() for r in errors).lower()

    @pytest.mark.asyncio
    @_feed_env_absent()
    async def test_ordinary_transport_error_stays_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        f = _fetcher()
        f._alpaca_client.get = AsyncMock(side_effect=httpx.ConnectError("refused"))

        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            df = await f.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))

        assert df.empty
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# ------------------------------------------------------------------ #
#  3. A mixed-basis store is detectable                               #
# ------------------------------------------------------------------ #


def _series(volumes: list[float], closes: list[float] | None = None) -> pd.DataFrame:
    n = len(volumes)
    closes = closes if closes is not None else [100.0] * n
    return pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC"),
            "close": closes,
            "volume": volumes,
        }
    )


class TestVolumeBasisSeamDetection:
    def test_finds_the_iex_to_sip_switchover(self) -> None:
        """~25x sustained volume step with a continuous close == a basis seam."""
        df = _series([5_000_000.0] * 30 + [125_000_000.0] * 30)
        seams = detect_volume_basis_seam(df)

        assert len(seams) == 1
        seam = seams[0]
        assert seam.date == "2024-01-31"  # first bar on the new basis (index 30)
        assert seam.ratio == pytest.approx(25.0, rel=0.01)
        assert seam.pre_median_volume == pytest.approx(5_000_000.0)
        assert seam.post_median_volume == pytest.approx(125_000_000.0)
        assert seam.close_step == pytest.approx(0.0, abs=1e-9)

    def test_finds_a_sip_to_iex_downgrade_seam_too(self) -> None:
        """Symmetric: a downgrade leaves the same seam, inverted."""
        df = _series([125_000_000.0] * 30 + [5_000_000.0] * 30)
        seams = detect_volume_basis_seam(df)

        assert len(seams) == 1
        assert seams[0].ratio == pytest.approx(0.04, rel=0.01)

    def test_uniform_basis_is_clean(self) -> None:
        df = _series([5_000_000.0 + 10_000.0 * i for i in range(60)])
        assert detect_volume_basis_seam(df) == []

    def test_single_day_volume_spike_is_not_a_seam(self) -> None:
        """An earnings bar is a SPIKE, not a level shift — must not false-alarm."""
        vols = [5_000_000.0] * 60
        vols[30] = 200_000_000.0
        assert detect_volume_basis_seam(_series(vols)) == []

    def test_price_scale_seam_is_not_reported_as_a_basis_seam(self) -> None:
        """A split/scale seam moves the CLOSE; the volume-basis seam does not.

        Guards against double-reporting what
        ``scripts/audit_price_cache_adjustment.py`` already owns.
        """
        closes = [100.0] * 30 + [25.0] * 30
        df = _series([5_000_000.0] * 30 + [125_000_000.0] * 30, closes=closes)
        assert detect_volume_basis_seam(df) == []

    def test_series_shorter_than_two_windows_returns_no_seams(self) -> None:
        """A window that cannot sit fully on BOTH sides proves nothing.

        The frame below carries a real 25x step, so this only passes because the
        comparison never runs — a half-populated trailing window would otherwise
        report a seam off 4 bars of evidence.
        """
        df = _series([5_000_000.0] * 5 + [125_000_000.0] * 4)  # 9 rows, 2*window == 10
        assert detect_volume_basis_seam(df, window=5) == []

    def test_empty_frame_returns_no_seams(self) -> None:
        assert detect_volume_basis_seam(pd.DataFrame()) == []

    def test_missing_columns_return_no_seams(self) -> None:
        df = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=60, freq="D")})
        assert detect_volume_basis_seam(df) == []

    def test_zero_volume_prefix_does_not_divide_by_zero(self) -> None:
        df = _series([0.0] * 30 + [125_000_000.0] * 30)
        assert detect_volume_basis_seam(df) == []

    def test_reports_one_seam_per_switchover_not_one_per_window(self) -> None:
        """The sliding window straddles the step for ~2*window bars."""
        df = _series([5_000_000.0] * 40 + [125_000_000.0] * 40)
        assert len(detect_volume_basis_seam(df)) == 1
