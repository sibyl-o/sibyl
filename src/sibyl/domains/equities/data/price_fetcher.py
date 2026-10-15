"""Fetch daily OHLCV data from Alpaca and reference data from Polygon.

Primary price source is the Alpaca **consolidated tape** (SIP), split+dividend
adjusted, with 6+ years of history.  Polygon is retained for corporate actions
(splits, dividends) which Alpaca does not expose.

Requires ``ALPACA_API_KEY`` + ``ALPACA_API_SECRET`` env vars for prices.
Requires ``POLYGON_API_KEY`` env var for splits/dividends (optional).

Usage:
    fetcher = EquityPriceFetcher()
    df = await fetcher.fetch_daily("AAPL", date(2020, 1, 1), date(2026, 3, 1))

Feed / volume basis
-------------------
Until 2026-08-01 this module pinned ``{"feed": "iex"}``.  IEX is a **single
exchange**, not the consolidated tape, so the ``volume`` and ``vwap`` columns
were IEX-only.  Measured against an independent vendor for 2026-07-31, stored
volume was **3-8% of true** and the share varied **2.6x across tickers**
(JPM 3.08% ... KO 7.99%).  Prices were essentially exact — the defect is
confined to the two trade-weighted fields.  A *constant* fraction would cancel
in a cross-sectional ranking; a *ticker-specific* one does not, and 8 of v7's
97 trained features (8.33% of split importance) plus 4 R sleeves are built on
price x volume.  See ``docs/audits/2026-08-01-data-layer-audit.md`` §7.

The feed is therefore a named, validated, overridable choice rather than a bare
literal (:func:`resolve_price_feed`): the default is the consolidated tape, an
unknown value is refused, and selecting a single-exchange feed logs a WARNING
naming the consequence.  Downgrading has to be an act, not a typo.

**Mixed-basis hazard.** ``EquityDataStore.save_prices`` MERGES by default
(``drop_duplicates(subset=["date"], keep="last")``), so appending consolidated
bars onto an IEX-basis history leaves a ~25x volume level step at the
switchover date with a perfectly continuous close — the volume-axis sibling of
the price scale seam in ``docs/runbooks/price_cache_seam_repair.md``, and just
as invisible to a missing-row gap check.  The remedy is a **full-history
overwrite re-ingest** (``scripts/reingest_ticker_prices.py``, which passes
``save_prices(..., overwrite=True)``), not the daily merge path.
:func:`detect_volume_basis_seam` detects the seam if one is created anyway.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime

import httpx
import pandas as pd

logger = logging.getLogger(__name__)

ALPACA_DATA_URL = "https://data.alpaca.markets"
POLYGON_BASE = "https://api.polygon.io"

# Alpaca returns max 10,000 bars per page; we paginate automatically.
_ALPACA_PAGE_LIMIT = 10_000

# ── Feed selection ───────────────────────────────────────────
# EVERY OHLCV FIELD IS FEED-SCOPED. `volume` and `vwap` obviously so — Alpaca
# derives both from the trades the selected feed reports. But so are the prices,
# and an earlier revision of this comment claimed the opposite ("open/high/low/
# close are essentially feed-invariant"). That was never measured and it is false.
#
# Measured 2026-08-02 across 150 tickers / 225,031 overlapping rows, IEX vs SIP,
# same symbols, same dates, same `adjustment="all"`:
#
#     column   rows differing   median rel diff   p99      max
#     open         96.0%            0.28%        3.36%    82%
#     high         90.0%            0.15%        3.34%    81%
#     low          90.7%            0.19%        3.47%    82%
#     close        90.6%            0.06%        3.43%    82%
#     vwap         97.3%            0.16%        3.37%   100%
#
# The reason is structural: a feed's "close" is its LAST TRADE, and IEX is ~4% of
# consolidated volume, so for a name that does not print there near the bell the
# IEX close is an earlier intraday price. Expressed against that day's consolidated
# high-low range, |close_IEX - close_SIP| has a median of 0.025 but a p90 of 0.538,
# and exceeds half the range on 10.8% of days.
#
# CONSEQUENCE FOR CALLERS: switching feeds changes the PRICE SERIES, therefore every
# return, momentum, volatility and range feature, AND the forward-return LABELS a
# model is fit on. It is not a volume-only knob. A model must be served the feed it
# was trained on; see `SIBYL_EQUITY_PRICE_FEED` and the operator note in
# /etc/sibyl/env. The tails also differ by corporate-action ADJUSTMENT, not just
# staleness: 5 of 455 tickers show a persistent ratio step between feeds (CTRA
# 5.59x, DOC 1.52x, GE 1.27x, FDX 1.26x, APTV 1.19x), and the consolidated store
# additionally violates `volume_SIP >= volume_IEX` on 266 rows — so "consolidated"
# is not automatically "correct" either.

#: Consolidated tape (SIP) — every US exchange + TRF.  Whole-market volume/VWAP.
FEED_CONSOLIDATED = "sip"

#: IEX only.  A SINGLE exchange: ~3-8% of consolidated volume, share varies 2.6x
#: across tickers.  Free-tier entitlement; retained as a deliberate escape hatch.
FEED_IEX_SINGLE_EXCHANGE = "iex"

#: Volume/VWAP basis implied by each feed.  Keys are the only accepted feeds.
_VOLUME_BASIS: dict[str, str] = {
    FEED_CONSOLIDATED: "consolidated",
    FEED_IEX_SINGLE_EXCHANGE: "single_exchange_iex",
}

#: What we request unless someone deliberately asks otherwise.
DEFAULT_PRICE_FEED = FEED_CONSOLIDATED

#: Operator override, e.g. to fall back to IEX if the SIP entitlement lapses.
PRICE_FEED_ENV_VAR = "SIBYL_EQUITY_PRICE_FEED"


def volume_basis_for_feed(feed: str) -> str:
    """Return the volume/VWAP basis label for ``feed``.

    Raises:
        ValueError: on an unrecognised feed.
    """
    try:
        return _VOLUME_BASIS[feed]
    except KeyError:
        raise ValueError(f"Unknown equity price feed {feed!r}") from None


def resolve_price_feed(explicit: str = "") -> str:
    """Resolve the Alpaca data feed: explicit arg > env var > default.

    Fail-closed by design.  An unrecognised value raises instead of falling back,
    because every silent fallback here is a fallback to *less* of the tape, and
    a partial tape looks exactly like a full one until someone reconciles
    against an outside vendor.

    Selecting anything other than the consolidated tape logs a WARNING naming
    the consequence, so a downgrade shows up in the journal rather than only in
    a diff nobody re-reads.

    Args:
        explicit: Caller-supplied feed.  Empty/whitespace means "not specified".

    Returns:
        One of :data:`FEED_CONSOLIDATED` / :data:`FEED_IEX_SINGLE_EXCHANGE`.

    Raises:
        ValueError: if the resolved value is not a known feed.
    """
    known = ", ".join(sorted(_VOLUME_BASIS))

    chosen = (explicit or "").strip().lower()
    source = "argument"
    if not chosen:
        chosen = os.environ.get(PRICE_FEED_ENV_VAR, "").strip().lower()
        source = PRICE_FEED_ENV_VAR
    if not chosen:
        chosen = DEFAULT_PRICE_FEED
        source = "default"

    if chosen not in _VOLUME_BASIS:
        raise ValueError(
            f"Unknown equity price feed {chosen!r} (from {source}). Known feeds: {known}."
        )

    if chosen != FEED_CONSOLIDATED:
        logger.warning(
            "Equity price feed DOWNGRADED to %r (from %s): volume and vwap will be "
            "single-exchange, NOT the consolidated tape (~3-8%% of true volume, share "
            "varies 2.6x across tickers). Cross-sectional volume features "
            "(adv_20, turnover_1m, dollar_volume_1m, gkx_*) become ticker-biased. "
            "Set %s=%s to restore the consolidated tape.",
            chosen,
            source,
            PRICE_FEED_ENV_VAR,
            FEED_CONSOLIDATED,
        )

    return chosen


# ── Mixed-basis seam detection ───────────────────────────────


@dataclass(frozen=True)
class VolumeBasisSeam:
    """A volume-basis discontinuity inside one stored price series.

    Attributes:
        date: ISO date of the first bar on the NEW basis.
        ratio: post-window median volume / pre-window median volume.
            ~25 for an IEX->SIP upgrade seam, ~0.04 for the reverse.
        pre_median_volume: Median volume over the ``window`` bars before.
        post_median_volume: Median volume over the ``window`` bars from the seam.
        close_step: ``|close_t / close_{t-1} - 1|`` at the seam — near zero for a
            basis seam, which is what separates it from a split/scale seam.
    """

    date: str
    ratio: float
    pre_median_volume: float
    post_median_volume: float
    close_step: float


def detect_volume_basis_seam(
    prices: pd.DataFrame,
    *,
    window: int = 20,
    min_ratio: float = 6.0,
    max_close_step: float = 0.35,
) -> list[VolumeBasisSeam]:
    """Find IEX<->SIP volume-basis seams in a stored daily price series.

    The signature is a **sustained level shift** in volume (median over
    ``window`` bars each side changing by >= ``min_ratio`` in either direction)
    across a bar whose **close is continuous** (step <= ``max_close_step``).
    Continuity of the close is what distinguishes this from the price scale seam
    that ``scripts/audit_price_cache_adjustment.py`` already owns, and comparing
    medians rather than adjacent bars is what keeps an earnings-day volume spike
    from false-alarming.

    Pure: reads the frame, never mutates it, never touches the store.

    Args:
        prices: Frame with ``date``, ``close``, ``volume`` columns.  Anything
            else (empty, short, missing columns) yields no seams.
        window: Bars of median on each side of a candidate seam.
        min_ratio: Minimum fold-change in the median volume level.
        max_close_step: Maximum ``|close`` return`|`` at the seam bar.

    Returns:
        One :class:`VolumeBasisSeam` per switchover, newest last.  Empty when
        the series is single-basis (the expected result after a full-history
        overwrite re-ingest).
    """
    required = {"date", "close", "volume"}
    if prices is None or prices.empty or not required.issubset(prices.columns):
        return []

    # NB: no separate length guard. `range(window, len - window + 1)` below is
    # already empty for exactly `len < 2 * window`, so a short series yields no
    # candidates by construction; a second check would be dead code that no
    # mutation can redden.
    df = prices.sort_values("date").reset_index(drop=True)
    volume = pd.to_numeric(df["volume"], errors="coerce")
    close = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    dates = pd.to_datetime(df["date"], utc=True, errors="coerce")

    # Step 1 — DETECT on medians. A median ignores an earnings-day spike, so
    # only a sustained level change can clear `min_ratio`.
    candidates: list[_SeamCandidate] = []
    for i in range(window, len(df) - window + 1):
        pre = float(volume.iloc[i - window : i].median())
        post = float(volume.iloc[i : i + window].median())
        if not (pre > 0.0) or not (post > 0.0):
            continue

        ratio = post / pre
        if max(ratio, 1.0 / ratio) < min_ratio:
            continue

        # Step 2 — LOCALIZE on means. The median ratio saturates into a flat
        # plateau across the whole straddling range (it hits its final value as
        # soon as half the window has crossed over), so it cannot say WHICH bar
        # the switchover is. The mean ratio rises and falls smoothly, peaking
        # exactly at the switchover bar.
        pre_mean = float(volume.iloc[i - window : i].mean())
        post_mean = float(volume.iloc[i : i + window].mean())
        if not (pre_mean > 0.0) or not (post_mean > 0.0):
            continue
        mean_ratio = post_mean / pre_mean
        sharpness = max(mean_ratio, 1.0 / mean_ratio)

        candidates.append(_SeamCandidate(i, sharpness, ratio, pre, post))

    if not candidates:
        return []

    # The window straddles one switchover for ~2*window bars — collapse each
    # contiguous run to its sharpest bar, which is the switchover itself.
    peaks: list[_SeamCandidate] = []
    run: list[_SeamCandidate] = []
    for cand in candidates:
        if run and cand.index != run[-1].index + 1:
            peaks.append(max(run, key=lambda c: c.sharpness))
            run = []
        run.append(cand)
    if run:
        peaks.append(max(run, key=lambda c: c.sharpness))

    # Step 3 — DISCRIMINATE at the located bar. A basis switch leaves the close
    # continuous; a split / price scale seam does not. Checking this only at the
    # located bar (not at every straddling window) is what keeps a price scale
    # seam from leaking through as two adjacent volume seams.
    seams: list[VolumeBasisSeam] = []
    for peak in peaks:
        prev_close, cur_close = close[peak.index - 1], close[peak.index]
        if not (prev_close > 0.0) or not (cur_close > 0.0):
            continue
        close_step = float(abs(cur_close / prev_close - 1.0))
        if close_step > max_close_step:
            continue

        ts = dates.iloc[peak.index]
        seams.append(
            VolumeBasisSeam(
                date="" if pd.isna(ts) else ts.date().isoformat(),
                ratio=peak.ratio,
                pre_median_volume=peak.pre_median,
                post_median_volume=peak.post_median,
                close_step=close_step,
            )
        )
    return seams


@dataclass(frozen=True)
class _SeamCandidate:
    """One straddling window considered by :func:`detect_volume_basis_seam`."""

    index: int
    sharpness: float
    ratio: float
    pre_median: float
    post_median: float


class EquityPriceFetcher:
    """Fetch daily OHLCV candles from Alpaca, reference data from Polygon.

    Attributes:
        feed: Resolved Alpaca data feed (see :func:`resolve_price_feed`).
        volume_basis: Basis label for the ``volume``/``vwap`` columns this
            fetcher will return — ``"consolidated"`` or ``"single_exchange_iex"``.
    """

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        polygon_api_key: str = "",
        *,
        alpaca_base_url: str = ALPACA_DATA_URL,
        polygon_base_url: str = POLYGON_BASE,
        timeout: float = 30.0,
        feed: str = "",
    ) -> None:
        self._alpaca_key = api_key or os.environ.get("ALPACA_API_KEY", "")
        self._alpaca_secret = api_secret or os.environ.get("ALPACA_API_SECRET", "")
        self._polygon_key = polygon_api_key or os.environ.get("POLYGON_API_KEY", "")
        self.feed = resolve_price_feed(feed)

        self._alpaca_client = httpx.AsyncClient(
            base_url=alpaca_base_url,
            timeout=timeout,
        )
        self._polygon_client = httpx.AsyncClient(
            base_url=polygon_base_url,
            timeout=timeout,
        )

    @property
    def volume_basis(self) -> str:
        """Basis of the ``volume``/``vwap`` columns this fetcher returns."""
        return volume_basis_for_feed(self.feed)

    async def close(self) -> None:
        """Close all underlying HTTP clients."""
        await self._alpaca_client.aclose()
        await self._polygon_client.aclose()

    def _require_alpaca(self) -> tuple[str, str]:
        if not self._alpaca_key or not self._alpaca_secret:
            raise ValueError(
                "ALPACA_API_KEY and ALPACA_API_SECRET are required. "
                "Get free keys at https://alpaca.markets"
            )
        return self._alpaca_key, self._alpaca_secret

    def _require_polygon(self) -> str:
        if not self._polygon_key:
            raise ValueError(
                "POLYGON_API_KEY is required for splits/dividends. "
                "Get a free key at https://polygon.io"
            )
        return self._polygon_key

    # ── Price data (Alpaca IEX) ───────────────────────────────

    async def fetch_daily(
        self,
        ticker: str,
        start: date,
        end: date,
        *,
        raise_on_error: bool = False,
    ) -> pd.DataFrame:
        """Fetch daily OHLCV bars for a ticker from Alpaca.

        Requests :attr:`feed` (default: the consolidated tape) with
        split+dividend adjustment.  Automatically paginates if the date range
        contains >10,000 bars.

        ``volume`` and ``vwap`` are on :attr:`volume_basis`; ``open/high/low/
        close`` are feed-invariant in practice.  The basis is stamped into
        ``df.attrs`` so an in-process caller can tell what it just received
        (pandas drops ``attrs`` on ``to_parquet``, so this never alters the
        stored schema).

        Args:
            ticker: Stock ticker symbol (e.g. "AAPL").
            start: Start date (inclusive).
            end: End date (inclusive).
            raise_on_error: Re-raise an HTTP status or connect/timeout failure
                (after logging it) instead of returning the empty frame. The
                default keeps every existing caller's behaviour, where a failed
                fetch and a range with no bars both come back empty. A bulk pull
                that must not record a failure as "no bars" passes True
                (``scripts/pull_sip_history.py``).

        Returns:
            DataFrame with columns: date, open, high, low, close, volume, vwap.
        """
        api_key, api_secret = self._require_alpaca()
        ticker = ticker.upper()
        empty = pd.DataFrame(
            columns=["date", "open", "high", "low", "close", "volume", "vwap"],
        )
        self._stamp_basis(empty)

        headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": api_secret,
        }
        params: dict[str, str | int] = {
            "timeframe": "1Day",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "limit": _ALPACA_PAGE_LIMIT,
            "feed": self.feed,
            "adjustment": "all",
        }

        all_bars: list[dict] = []
        page_token: str | None = None

        while True:
            if page_token:
                params["page_token"] = page_token
            elif "page_token" in params:
                del params["page_token"]

            try:
                resp = await self._alpaca_client.get(
                    f"/v2/stocks/{ticker}/bars",
                    headers=headers,
                    params=params,
                )
                resp.raise_for_status()
                data = resp.json()
            except httpx.HTTPStatusError as exc:
                # A 403/422 is a data-plan ENTITLEMENT failure, not a per-ticker
                # miss: SIP needs a paid Alpaca plan, IEX does not. It fails for
                # every symbol at once, and at WARNING inside an ingest loop it
                # reads as "no new bars" — a silent, total outage. Log it loudly
                # enough to be actionable (cf. monitoring/feed_health.py).
                if exc.response is not None and exc.response.status_code in (401, 403, 422):
                    logger.error(
                        "Alpaca %s fetch REJECTED for %s (HTTP %s) — check the Alpaca "
                        "data-plan entitlement; the free tier is IEX-only and 403/422s "
                        "on the %s consolidated feed. Set %s=%s to fall back to the "
                        "single-exchange feed (degrades volume/vwap). Detail: %s",
                        self.feed,
                        ticker,
                        exc.response.status_code,
                        FEED_CONSOLIDATED,
                        PRICE_FEED_ENV_VAR,
                        FEED_IEX_SINGLE_EXCHANGE,
                        exc,
                    )
                else:
                    logger.warning("Alpaca %s fetch failed for %s: %s", self.feed, ticker, exc)
                if raise_on_error:
                    raise
                return empty
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning("Alpaca %s fetch failed for %s: %s", self.feed, ticker, exc)
                if raise_on_error:
                    raise
                return empty

            bars = data.get("bars") or []
            all_bars.extend(bars)

            page_token = data.get("next_page_token")
            if not page_token:
                break

        if not all_bars:
            logger.info("No price data for %s (%s to %s)", ticker, start, end)
            return empty

        rows = []
        for bar in all_bars:
            ts = bar["t"]
            if isinstance(ts, str):
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            else:
                dt = datetime.fromtimestamp(ts / 1000, tz=UTC)
            rows.append(
                {
                    "date": dt,
                    "open": float(bar["o"]),
                    "high": float(bar["h"]),
                    "low": float(bar["l"]),
                    "close": float(bar["c"]),
                    "volume": float(bar["v"]),
                    "vwap": float(bar.get("vw", 0.0)),
                }
            )

        df = pd.DataFrame(rows)
        self._stamp_basis(df)
        logger.info(
            "Fetched %d daily bars for %s (%s to %s) via Alpaca feed=%s (volume basis: %s)",
            len(df),
            ticker,
            start,
            end,
            self.feed,
            self.volume_basis,
        )
        return df

    def _stamp_basis(self, df: pd.DataFrame) -> None:
        """Record the feed provenance on the frame's in-process metadata.

        ``DataFrame.attrs`` is not persisted by ``to_parquet``, so this is a
        hint for in-process callers only and cannot alter the stored schema.
        """
        df.attrs["price_feed"] = self.feed
        df.attrs["volume_basis"] = self.volume_basis

    # ── Corporate actions (Polygon — still useful on free tier) ──

    async def fetch_splits(self, ticker: str) -> list[dict]:
        """Fetch stock split history from Polygon.

        Returns:
            List of dicts with keys: execution_date, split_from, split_to.
        """
        key = self._require_polygon()
        ticker = ticker.upper()

        try:
            resp = await self._polygon_client.get(
                "/v3/reference/splits",
                params={"ticker": ticker, "apiKey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Polygon splits fetch failed for %s: %s", ticker, exc)
            return []

        results = data.get("results", [])
        splits = []
        for r in results:
            splits.append(
                {
                    "execution_date": r.get("execution_date", ""),
                    "split_from": r.get("split_from", 0),
                    "split_to": r.get("split_to", 0),
                }
            )

        logger.info("Fetched %d splits for %s", len(splits), ticker)
        return splits

    async def fetch_dividends(self, ticker: str) -> list[dict]:
        """Fetch dividend history from Polygon.

        Returns:
            List of dicts with keys: ex_dividend_date, cash_amount,
            declaration_date, pay_date, frequency.
        """
        key = self._require_polygon()
        ticker = ticker.upper()

        try:
            resp = await self._polygon_client.get(
                "/v3/reference/dividends",
                params={"ticker": ticker, "apiKey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Polygon dividends fetch failed for %s: %s", ticker, exc)
            return []

        results = data.get("results", [])
        dividends = []
        for r in results:
            dividends.append(
                {
                    "ex_dividend_date": r.get("ex_dividend_date", ""),
                    "cash_amount": float(r.get("cash_amount", 0.0)),
                    "declaration_date": r.get("declaration_date", ""),
                    "pay_date": r.get("pay_date", ""),
                    "frequency": int(r.get("frequency", 0)),
                }
            )

        logger.info("Fetched %d dividends for %s", len(dividends), ticker)
        return dividends
