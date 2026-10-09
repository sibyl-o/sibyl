"""Paper price feeds — update PaperMarketClient prices from real market data.

During paper trading, contract prices need to move based on real data rather
than sitting static at 50¢. Each domain has a price feed that derives prices
from a simpler model than the full prediction model:

- **Crypto**: Black-Scholes from spot → full model uses XGBoost+BS+Dirichlet
- **Weather**: Raw GFS CDF (no bias correction) → full model uses bias-corrected CDF+XGBoost

This creates realistic edge: the full model sees patterns the price feed doesn't.

Usage:
    feed = PaperPriceFeed(paper_client, price_service, registry)
    await feed.update(contract_ids)  # Called each poll cycle
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.crypto.expiry import time_to_expiry_days

if TYPE_CHECKING:
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.registry import DomainRegistry
    from sibyl.domains.weather.data.forecast_service import WeatherForecastService
    from sibyl.markets.paper_client import PaperMarketClient

logger = logging.getLogger(__name__)

# Default BS parameters
_DEFAULT_VOL = {"BTC": 0.65, "ETH": 0.75}
_DEFAULT_RISK_FREE = 0.045


def _normal_cdf(x: float) -> float:
    """Standard normal CDF."""
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _bs_survival(spot: float, strike: float, tte_years: float, vol: float, r: float) -> float:
    """Unclamped Black-Scholes P(S_T > strike). Callers validate the inputs."""
    d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte_years) / (vol * math.sqrt(tte_years))
    return _normal_cdf(d2)


def _is_price(value: float) -> bool:
    """Is ``value`` a usable price level — finite and strictly positive?

    ``value <= 0`` alone is not that test: ``nan <= 0`` is False, so a NaN
    (a bar with no close) walks through a ``<= 0`` guard into ``math.log``.
    """
    return math.isfinite(value) and value > 0


# The three helpers below return PROBABILITIES, never prices — or ``None``
# when the inputs describe no event they can price (a spot, strike or bound
# that is not a price; a horizon that is not a number). Never 0.5: a coin-flip
# for a failed fetch is the degenerate answer that passes every partition
# check — spot 0 used to send BOTH tails to 50c while every band refused, a
# book summing to exactly 1.00 (#2309's shape in `event_ladder`).
# They carry no floor and no ceiling. The venue's tick (1..99c) is a
# constraint on what can be POSTED, and it is applied exactly once, in
# `_post_cents`, where the price is posted. The two operations used to be
# conflated here as a [0.02, 0.98]
# clamp on the probability, and on a single binary contract that reads as a
# harmless "a market never quotes certainty" — but the crypto event is a
# PARTITION (one `less` tail, many `between` bands, one `greater` tail;
# exactly one settles YES), and a floor under every rung's probability
# manufactures mass. Measured over this feed's real path on a BTC hourly
# ladder (spot 100,000, 40 bands of width 250 spanning +/-5,000, vol 0.65,
# one hour out): true partition mass 1.0000, posted sum with the 2c floor
# 1.5700 — 24 of the 42 rungs have true mass below 0.001 and each was floored
# to 2c. A per-term clamp (clamping the two survivals before subtracting) is
# the other wrong answer: it preserves the sum but shaves the outermost band
# by 2c and credits it to the adjacent tail. The tick clamp is the only one
# whose distortion is bounded — at most one tick per rung — and it is the
# venue's own representation limit, not a statement about probability.
# Pinned by TestLadderPartition (sum over the real path) and by the per-rung
# tick assertions beside it.
#
# Each helper also carries a ``tte_years <= 0`` branch stating the VENUE'S
# settlement rule for an exact settlement value (strict tails, inclusive bands,
# the point a tail shares with its neighbour pays the BAND — evidenced by
# settled ``KXXRP-26SEP2008-B1.3899500`` [1.38, 1.3999] paying YES at exactly
# 1.3800). Two things about those branches, because reviewers have read them
# both ways:
#   1. They are UNREACHABLE in production. `PaperPriceFeed._update_one` returns
#      on `tte_days <= 0.0` before dispatching, and nothing outside this module
#      imports these helpers (checked against origin/main, 2026-09-21). They
#      are reached only by their unit tests.
#   2. They are NOT a settlement source, and must not become one. This feed's
#      spot is a Binance bar, not the venue's `expiration_value`; settlement is
#      the settler's job from Kalshi's `result`. A future caller wanting to
#      settle must read the venue, not call these.
# They are kept anyway because they are this module's only machine-checked
# statement of the venue's geometry, and that rule is what #2300 and the
# weather `T`-direction defect were both about. It IS pinned, not narrated:
# `test_zero_tte_atm_is_not_above`, `test_zero_tte_is_strictly_below` (asserting
# `_bs_below_prob(70700, 70700, 0.0) == 0.0`, the shared point NOT paying the
# tail) and the band's inclusive-bound cases at 1.38/1.3999. Flipping any of
# those three inequalities turns those tests red — measured 2026-09-21, after a
# reviewer proposed deleting the branches as untested dead code.


def _bs_prob(
    spot: float,
    strike: float,
    tte_years: float,
    vol: float,
    r: float = _DEFAULT_RISK_FREE,
) -> float | None:
    """Black-Scholes P(S_T > strike): the event a Kalshi ``greater`` tail settles.

    The venue's ``greater`` is STRICT — ``KXBTC-26SEP2115-T89299.99``
    (``floor_strike`` 89299.99) reads "is above 89299.99" / "$89,300 or
    above", and the strike_type vocabulary carries a separate
    ``greater_or_equal`` — so for an exact settlement value the tail pays iff
    ``spot > strike``; the point ``spot == strike`` belongs to the ``between``
    band whose cap it is. A bare probability: no floor, no ceiling (see
    `_post_cents`).

    ``None`` when the inputs describe no price (see the note above): never
    0.5. The ``tte_years <= 0`` branch is the venue's settlement rule stated
    for an EXACT settlement value; `PaperPriceFeed` never reaches it — it
    declines to price at close_time, because its spot is a Binance bar, not
    the venue's ``expiration_value``.
    """
    if not (_is_price(spot) and _is_price(strike) and math.isfinite(tte_years)):
        return None
    if tte_years <= 0:
        # Settled: the venue's rule for an exact value. Strictly above.
        return 1.0 if spot > strike else 0.0
    return _bs_survival(spot, strike, tte_years, vol, r)


def _bs_below_prob(
    spot: float,
    strike: float,
    tte_years: float,
    vol: float,
    r: float = _DEFAULT_RISK_FREE,
) -> float | None:
    """Black-Scholes P(S_T < strike): the event a Kalshi ``less`` tail settles.

    The venue's ``less`` is STRICT — ``KXBTC-26SEP2115-T70700`` (``cap_strike``
    70700) reads "is below 70700" / "$70,699.99 or below", and the vocabulary
    carries a separate ``less_or_equal``. While time remains, P(S < K) and
    1 - P(S > K) are the same number (the model is continuous). For an exact
    settlement value they differ at the one point ``spot == strike``:
    ``1 - _bs_prob`` paid there, and so did the ``between`` band whose floor
    is that same number (the tail and the first band SHARE their bound at
    the venue: ``T70700`` cap 70700, ``B70750`` floor 70700), so a feed that
    priced at expiry paid both rungs on one outcome. The band owns the point.

    ``None`` when the inputs describe no price — never 0.5 — and the
    ``tte_years <= 0`` branch is the venue's rule for an exact value, which
    `PaperPriceFeed` never asks for (see `_bs_prob`).
    """
    if not (_is_price(spot) and _is_price(strike) and math.isfinite(tte_years)):
        return None
    if tte_years <= 0:
        # Settled: the venue's rule for an exact value. Strictly below.
        return 1.0 if spot < strike else 0.0
    return 1.0 - _bs_survival(spot, strike, tte_years, vol, r)


def _bs_band_prob(
    spot: float,
    floor: float,
    cap: float,
    tte_years: float,
    vol: float,
    r: float = _DEFAULT_RISK_FREE,
) -> float | None:
    """Black-Scholes probability that floor <= price <= cap at expiry.

    A Kalshi ``between`` bracket settles YES iff the settlement value lands
    INSIDE its band, so its price is the band's mass,
    ``P(S > floor) - P(S > cap)`` — not the survival value at the ticker
    label. The label is the band's midpoint, and P(S > midpoint) of a narrow
    band straddling spot is ~0.5 while the band's mass is ~0.02 (#2300: 49c
    posted against a true 2c on ``KXBTC-26AUG2909-B69750``).

    Both bounds are INCLUSIVE, per the venue: ``floor_strike`` is documented
    as "Minimum expiration value that leads to a YES settlement" and
    ``cap_strike`` as the maximum; ``KXBTC-26SEP2115-B70750`` reads "between
    70700-70799.99" / "$70,700 to 70,799.99"; and on the settled record
    ``KXXRP-26SEP2008-B1.3899500`` [1.38, 1.3999] paid YES on an
    ``expiration_value`` of exactly 1.3800 (1 of that event's 75 rungs; its
    lower neighbour [1.36, 1.3799] and both tails paid NO), while
    ``KXXRP-26SEP1819-B1.3899500`` paid YES at exactly 1.3999. The tails are
    strict (`_bs_prob`, `_bs_below_prob`), so a bound shared with a tail pays
    exactly one rung.

    No clamp on the mass — see the note above `_bs_prob`. The mass is a
    probability in [0, 1] by construction (two survivals of one distribution,
    monotone in the strike).

    ``None`` when the arguments do not describe a band — a spot, bound or
    horizon that is not a price / a number, or ``floor >= cap`` — so the
    caller posts nothing rather than a number for an event it cannot
    describe. The ``tte_years <= 0`` branch is the venue's rule for an exact
    settlement value, which `PaperPriceFeed` never asks for (see `_bs_prob`).
    """
    if (
        not (_is_price(spot) and _is_price(floor) and _is_price(cap) and math.isfinite(tte_years))
        or floor >= cap
    ):
        return None
    if tte_years <= 0:
        # Settled: the venue's rule for an exact value. Inclusive at both bounds.
        return 1.0 if floor <= spot <= cap else 0.0
    return _bs_survival(spot, floor, tte_years, vol, r) - _bs_survival(spot, cap, tte_years, vol, r)


def _post_cents(prob: float) -> int:
    """The venue's tick for a probability: 1..99 whole cents.

    This is the ONLY clamp on the crypto path, and it is a posting constraint:
    Kalshi quotes 1c to 99c, so a probability that rounds to 0 posts 1c and
    one that rounds to 100 posts 99c. It says nothing about the probability
    itself, and its distortion is bounded — at most one tick per rung — which
    is what lets a partition's posted values still sum to ~1 (the probability
    clamp this replaced did not: see `_bs_prob`).
    """
    return max(1, min(99, round(prob * 100)))


def _as_bound(value: object) -> float | None:
    """A venue bound (``floor_strike`` / ``cap_strike``) as a float, else None."""
    if value is None:
        return None
    try:
        bound = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return bound if math.isfinite(bound) else None


class PaperPriceFeed:
    """Updates PaperMarketClient prices from real crypto spot data."""

    def __init__(
        self,
        client: PaperMarketClient,
        price_service: CryptoPriceService,
        registry: DomainRegistry,
    ) -> None:
        self._client = client
        self._price_service = price_service
        self._registry = registry
        # Retained references to in-flight fire-and-forget supplementary
        # (IV + options-summaries) refresh tasks — without a strong reference
        # asyncio may GC a running task mid-flight.
        self._iv_tasks: set[asyncio.Task[None]] = set()
        # contract_types this feed has already complained it cannot price — one
        # log line per type per FEED INSTANCE, not one per rung per cycle. Per
        # instance, deliberately: an instance is one paper book, and a second
        # book hitting the same parser regression is a separate fact worth its
        # own line. (Making this a class attribute would silence the second
        # book; `test_a_second_feed_warns_about_the_same_type` pins that.)
        self._warned_types: set[str] = set()

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """Refresh spot data for specified assets regardless of contract list.

        Use this to bootstrap price data when no contracts exist yet.
        """
        # Each refresher guarded independently (mirrors the live
        # _refresh_supplementary_safe path) so an IV failure at startup
        # doesn't skip the options-summaries seed, and vice versa.
        for asset in assets or ["BTC", "ETH"]:
            try:
                await self._price_service.refresh(asset)
            except Exception:
                logger.debug("Asset refresh failed for %s", asset, exc_info=True)
            try:
                await self._price_service.refresh_iv(asset)
            except Exception:
                logger.debug("Bootstrap IV refresh failed for %s", asset, exc_info=True)
            try:
                await self._price_service.refresh_options_summaries(asset)
            except Exception:
                logger.debug(
                    "Bootstrap options-summaries refresh failed for %s", asset, exc_info=True
                )

    async def update(self, contract_ids: list[str]) -> None:
        """Update paper contract prices based on current spot data.

        For each crypto contract, derive an implied price from Black-Scholes
        using real spot data and set it on the paper client.

        Refreshes spot prices from Binance before computing contract prices,
        so that probabilities move with the real market.
        """
        # Refresh spot prices for assets referenced in contract IDs.
        # Simple extraction avoids double-parsing each contract.
        refreshed: set[str] = set()
        for cid in contract_ids:
            upper = cid.upper()
            for asset in ("BTC", "ETH"):
                if asset in upper and asset not in refreshed:
                    refreshed.add(asset)
                    try:
                        n = await self._price_service.refresh(asset)
                        if n > 0:
                            logger.info(
                                "Price feed refreshed %s: %d new bars",
                                asset,
                                n,
                            )
                    except Exception:
                        logger.debug(
                            "Price refresh failed for %s",
                            asset,
                            exc_info=True,
                        )

        # Live supplementary top-up per refreshed asset: implied vol AND
        # per-strike options summaries. Without these the crypto _iv_cache is
        # populated ONCE at startup (from the daily parquet via
        # preload_supplementary) and the _options_summaries_cache NEVER (its
        # only producer is this call) — so every SVI/eSSVI surface + IV
        # feature runs on stale vol and the per-strike chain / options-implied
        # priors are empty. Fired as fire-and-forget tasks so a slow Deribit
        # call can NEVER stall the trading cycle. Both refreshers' cooldowns
        # are leases (stamped before the fetch), so concurrent tasks no-op; a
        # failure inside the task never touches the cycle.
        for asset in refreshed:
            task = asyncio.create_task(self._refresh_supplementary_safe(asset))
            self._iv_tasks.add(task)
            task.add_done_callback(self._iv_tasks.discard)

        # Update contract prices from refreshed spot data
        for contract_id in contract_ids:
            try:
                self._update_one(contract_id)
            except Exception:
                logger.debug("Price feed skip %s", contract_id, exc_info=True)

    async def _refresh_supplementary_safe(self, asset: str) -> None:
        """Refresh IV + options summaries, swallowing failures — detached task.

        Each refresher is guarded independently so an IV failure never skips
        the options-summaries refresh (and vice versa).
        """
        try:
            await self._price_service.refresh_iv(asset)
        except Exception:
            logger.debug("live IV refresh failed for %s", asset, exc_info=True)
        try:
            await self._price_service.refresh_options_summaries(asset)
        except Exception:
            logger.debug("live options-summaries refresh failed for %s", asset, exc_info=True)

    def _update_one(self, contract_id: str) -> None:
        """Update a single contract's paper price."""
        # Real-quote precedence (quote-fix): a contract carrying a kalshi_live
        # quote (scan harvest / public sweep) must NOT be displaced by this
        # synthetic BS-from-spot price. set_price is also protected client-side;
        # skipping here avoids the wasted parse+BS work and the debug-log noise.
        qq = getattr(self._client, "quote_quality", None)
        if qq is not None:
            info = qq(contract_id)
            if info is not None and info.get("source") == "kalshi_live":
                return
        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "crypto":
            return

        asset = metadata.extra.get("asset", "BTC")

        # Get latest spot from price service
        prices = self._price_service.get_prices(asset, lookback_bars=1)
        if prices.empty:
            logger.debug(
                "Price feed refuses %s: no %s bars to read a spot from", contract_id, asset
            )
            return

        spot = float(prices["close"].iloc[-1])
        # The one spot guard on this path, BEFORE dispatch: a zero or failed
        # close is not a price, and NaN is the one a `<= 0` test cannot see.
        # Refused by inspection, not by crash — a NaN used to reach
        # `round(nan * 100)` and raise into the per-contract except in
        # `update()`, a traceback at debug per rung per cycle.
        if not _is_price(spot):
            logger.debug(
                "Price feed refuses %s: %s spot %r is not a price", contract_id, asset, spot
            )
            return

        # Time to expiry, from the one crypto expiry contract
        # (domains/crypto/expiry.py). This used to rebuild the expiry as
        # 23:59:59 on the UTC expiry day and discard the ET hour the parser had
        # already resolved, so a Kalshi hourly crypto contract was priced at a
        # horizon of up to a full day: a synthetic quote pushed toward 50c, and
        # an edge measured against a price the real market never showed.
        tte_days = time_to_expiry_days(metadata.extra, datetime.now(UTC))
        if tte_days is None:
            logger.debug("Price feed refuses %s: settlement instant unknowable", contract_id)
            return
        # At or past close_time (`time_to_expiry_days` clamps at 0.0) the feed
        # posts NOTHING. The venue has stopped trading, and an intrinsic
        # computed from OUR spot is not a settlement: the spot is a Binance
        # bar, the venue settles on its own index (`expiration_value`, #2296),
        # and settlement is the settler's job from Kalshi's `result`
        # (`settlement_poller`; `_settle_crypto_brackets` records a unanimous
        # panel rejection of spot-at-expiry as a settlement source). What is
        # peculiar to close_time is the SOURCE, not the arithmetic: marks
        # manufactured after the venue stopped trading, from a bar that is not
        # the settlement value — and the off-grid seam, where a spot of
        # 70799.995 (between two bands' bounds; the venue prints on a 0.01
        # grid, our spot does not) satisfies NO band and the intrinsic paid no
        # rung at all. The last price posted before close_time stands as the
        # mark until the settler resolves the position.
        #
        # What this refusal does NOT fix, stated because an earlier draft of
        # this comment claimed it did: the 42-rung book summing to 140c against
        # a partition that pays 100. That over-round is `_post_cents`'s 1c
        # floor across many near-zero rungs, and it is present at EVERY horizon
        # where the mass has concentrated on one rung — one second before close
        # the same ladder posts the same 99 + 41x1 = 140c, which
        # `test_one_second_before_close_the_ladder_still_posts` pins on
        # purpose. The ETH book an hour out sums to 136c for the same reason.
        # Refusing at tte <= 0 removes a wrong settlement source; it does not
        # touch that arithmetic.
        #
        # And closing the over-round is NOT a change to the clamp: 0c is not a
        # legal venue quote, so the floor cannot simply be relaxed, and the 99
        # ceiling leaves a 1c under-round of its own even if it were.
        #
        # Precisely, because a looser version of this sentence was false: a
        # [1, 99] per-rung clamp CAN yield a 42-rung book summing to 100
        # (59 + 41x1 is one). What it cannot do is (i) repair THIS book, or
        # (ii) GUARANTEE 100 for an arbitrary book — 42 equal rungs of 1/42 are
        # 2.38c each, round to 2c, and post 84.
        #
        # On (i), stated correctly this time: at close every rung is already AT
        # the boundary its true value is clamped to. The 41 losers are at 0 and
        # clamp UP to the 1c floor; the winner is at 1.0, `round(1.0 * 100)` is
        # 100, and `min(99, ...)` clamps it DOWN to the 99c ceiling. So the 40c
        # excess is the clamp's own distortion at both ends, and no per-rung
        # edit inside [1, 99] can reach it. (An earlier version of this line
        # called 99 "its own rounded value", which is wrong — it is the
        # ceiling.)
        #
        # So the fix is book-level, and NEITHER book-level form is complete:
        #   - Proportional rescaling misses in BOTH directions on its own
        #     counterexample: rescale the POSTED cents by 100/84 and each 2c
        #     becomes 2.381c, rounds back to 2c, and the book posts 84 again;
        #     rescale the PROBABILITIES and each 2.381c becomes 2.834c, rounds
        #     to 3c, and the book posts 126.
        #   - The general statement, since two narrower ones here were wrong
        #     first: ANY rule that prices identical rungs identically posts a
        #     multiple of the rung count, and 100 is not a multiple of 42. So
        #     every rule that does reach 100 must treat equal rungs unequally —
        #     largest-remainder breaks the tie by lot, cumulative rounding
        #     (q_i = round(S_i*100) - round(S_(i-1)*100), which telescopes to
        #     exactly 100) breaks it by position, posting sixteen 3c rungs and
        #     twenty-six 2c ones. Both are arbitrary with respect to the
        #     prices; neither is a rounding fix, they are allocation policies.
        #   - Skipping a rung whose probability rounds below the tick carries
        #     its own cost: this feed would quote a hole in a partition where
        #     every rung is a real market, and the skipped sub-tick mass leaves
        #     the book silently.
        #   - And with more than 100 rungs the 1c floor makes a 100c sum
        #     arithmetically impossible, whatever either form does.
        # Neither is expressible in `_post_cents`, which is the only claim this
        # comment needs to make.
        if tte_days <= 0.0:
            logger.debug(
                "Price feed posts nothing for %s: at or past close_time — settlement is "
                "the settler's job, not an intrinsic from our spot",
                contract_id,
            )
            return
        tte = tte_days / 365.25

        # The default is BTC's entry BY REFERENCE, not a copy of its literal, so
        # the table and the default cannot drift apart: `_DEFAULT_VOL["BTC"]`
        # moving to 0.66 now goes red (3 tests).
        #
        # Writing a literal back is caught, but not by any posted-cents
        # assertion: a digital's vol sensitivity here is ~0.33c per 0.01 of vol,
        # UNDER the tick's half-cent resolution, so `.get(asset, 0.66)` survives
        # every exact-cents test in the file, and `.get(asset, 0.65)` changes no
        # output at all.
        #
        # `test_the_default_arm_reads_the_table_not_a_copy_of_its_value` catches
        # both, by patching `_DEFAULT_VOL["BTC"]` to a sentinel and asserting
        # the vol handed to the pricer follows it. An earlier version of this
        # comment claimed the same-value literal was an equivalent mutant no
        # behavioural test could see. That was wrong, and two reviewers said so:
        # the table is an INPUT the test controls, so the correct code follows
        # the patch and every decoupled variant stays behind. The same
        # assertion kills the value-preserving family — `max(vol, 0.65)`,
        # `round(vol, 2)` — that an unperturbed comparison also cannot see.
        vol = _DEFAULT_VOL.get(asset, _DEFAULT_VOL["BTC"])

        # Price the event the venue settles. contract_type is the venue's own
        # strike_type as mapped by CryptoContractParser.parse_from_market, the
        # only path that may assign one (#2283):
        #   price_above   (greater)  P(S > strike)          strict tail
        #   price_below   (less)     P(S < strike)          strict tail
        #   price_between (between)  P(floor <= S <= cap)   inclusive band,
        #                            from the bounds the parser carries in
        #                            extra["floor"/"cap"]. extra["strike"] is
        #                            the ticker LABEL — the band's midpoint —
        #                            and is not a bound.
        # The tails are their own helpers, not `1 - P(S > K)` for `less`: the
        # two agree while time remains and disagree at expiry at the one
        # point the tail shares with its neighbouring band, where the venue
        # pays the band (see `_bs_below_prob`).
        # Any other type (UNVERIFIED_GEOMETRY, "generic", one added later)
        # names no settlement event this feed can price, so it posts NOTHING
        # and WARNS, once per type: in production `parse()` resolves through
        # the scanned-market cache and emits only the three types above or
        # None, so a fourth reaching here is a parser regression, and a
        # regression that darkens every crypto price must not be silent.
        # Every refusal from the spot read down leaves a log line; a book
        # that goes empty with zero signal is the failure mode, not a safe
        # default. (The kalshi_live precedence skip and non-crypto routing
        # above are not refusals and stay quiet on purpose.)
        # Until #2300 everything that was not price_below fell through to
        # P(S > strike): a between straddling spot posted ~49c against a true
        # ~2c, on 98.8% of the crypto ledger.
        contract_type = metadata.contract_type
        prob: float | None
        if contract_type == "price_between":
            floor = _as_bound(metadata.extra.get("floor"))
            cap = _as_bound(metadata.extra.get("cap"))
            if floor is None or cap is None:
                logger.debug("Price feed refuses %s: between bracket missing a bound", contract_id)
                return
            prob = _bs_band_prob(spot, floor, cap, tte, vol)
            if prob is None:
                logger.debug(
                    "Price feed refuses %s: floor %s / cap %s is not a band",
                    contract_id,
                    floor,
                    cap,
                )
                return
        elif contract_type in ("price_above", "price_below"):
            # Through `_as_bound`, as the band's bounds are: a raw
            # ``extra["strike"]`` compared with ``<= 0`` raised TypeError on a
            # string or None and let NaN through into ``math.log``.
            strike = _as_bound(metadata.extra.get("strike"))
            if strike is None:
                logger.debug(
                    "Price feed refuses %s: tail strike %r is not a number",
                    contract_id,
                    metadata.extra.get("strike"),
                )
                return
            tail = _bs_below_prob if contract_type == "price_below" else _bs_prob
            prob = tail(spot, strike, tte, vol)
            if prob is None:
                logger.debug(
                    "Price feed refuses %s: tail strike %s is not a price", contract_id, strike
                )
                return
        else:
            if contract_type not in self._warned_types:
                self._warned_types.add(contract_type)
                # ERROR, not WARNING: in production `parse()` emits only the
                # three types above or None, so a fourth arriving here is a
                # defect signal, not a runtime condition — and its symptom is
                # that crypto pricing goes dark, where the empty book is the
                # only other evidence. The dedupe bounds this at one line per
                # type per FEED (see `__init__`), so a 42-rung ladder is one
                # line, not 42 — but N paper books hitting the same parser
                # regression are N lines, deliberately.
                logger.error(
                    "Price feed posts nothing for %s: contract_type %r names no settlement "
                    "event this feed prices (price_above / price_below / price_between) — "
                    "a parser regression lands here; reported once per type per feed",
                    contract_id,
                    contract_type,
                )
            return

        # The one and only clamp on this path — the venue's tick, applied to
        # the POSTED price, never to the probability.
        self._client.set_price(contract_id, _post_cents(prob))


# ---------------------------------------------------------------------------
# Helpers for precipitation / snow CDFs
# ---------------------------------------------------------------------------


def _lognormal_exceedance(threshold: float, mu_ln: float, sigma_ln: float) -> float:
    """P(X > threshold) where log(X) ~ N(mu_ln, sigma_ln²)."""
    if threshold <= 0:
        return 0.99
    z = (math.log(threshold) - mu_ln) / sigma_ln
    return 1.0 - _normal_cdf(z)


# ---------------------------------------------------------------------------
# Weather paper price feed
# ---------------------------------------------------------------------------


class WeatherPaperPriceFeed:
    """Set paper contract prices from raw GFS forecast + simple CDF.

    Uses raw GFS forecast (NO bias correction, NO XGBoost) to derive
    contract probabilities.  This is the "naive market" view — a market
    participant who trusts raw NWP without corrections.

    The full WeatherPredictionModel (with bias correction + XGBoost) then
    finds edge where corrections matter, analogous to how crypto's
    PaperPriceFeed uses simple BS while the ML model uses XGBoost+BS.
    """

    # Raw GFS uncertainty (no bias correction → wider sigma)
    _RAW_SIGMA_F: float = 4.5  # Fahrenheit, typical 1-3 day GFS error
    _SNOW_SIGMA_LN: float = 0.8  # Wide log-normal σ for snowfall
    _PRECIP_SIGMA_LN: float = 0.7  # Log-normal σ for precipitation
    _WIND_SIGMA_MPH: float = 5.0  # Wind speed forecast error in mph

    def __init__(
        self,
        client: PaperMarketClient,
        forecast_service: WeatherForecastService,
        registry: DomainRegistry,
    ) -> None:
        self._client = client
        self._forecast_service = forecast_service
        self._registry = registry

    def update_prices(self, contract_ids: list[str]) -> None:
        """Update paper contract prices from raw GFS forecast."""
        for contract_id in contract_ids:
            try:
                self._update_one(contract_id)
            except Exception:
                logger.debug("Weather price feed skip %s", contract_id, exc_info=True)

    def _update_one(self, contract_id: str) -> None:
        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return

        city = metadata.extra.get("city", "")
        target_date = metadata.extra.get("target_date", "")
        threshold = metadata.extra.get("threshold")
        if not city or not target_date or threshold is None:
            return

        forecast = self._forecast_service.get_forecast(city, target_date)
        if forecast is None:
            return

        prob = self._raw_probability(metadata.contract_type, float(threshold), forecast)
        if prob is None:
            return

        price_cents = max(1, min(99, round(prob * 100)))
        self._client.set_price(contract_id, price_cents)

    def _raw_probability(
        self,
        contract_type: str,
        threshold: float,
        forecast: object,
    ) -> float | None:
        """Raw CDF probability WITHOUT bias correction."""
        if contract_type == "daily_high":
            temp = getattr(forecast, "forecast_high_f", None)
            if temp is None:
                return None
            z = (temp - threshold) / self._RAW_SIGMA_F
            return _normal_cdf(z)  # P(actual > threshold)

        if contract_type == "daily_low":
            temp = getattr(forecast, "forecast_low_f", None)
            if temp is None:
                return None
            z = (temp - threshold) / self._RAW_SIGMA_F
            return _normal_cdf(z)

        if contract_type == "snowfall":
            snow = getattr(forecast, "snowfall_sum_in", None)
            if snow is None or snow <= 0:
                return 0.05 if threshold <= 0.5 else 0.02
            mu_ln = math.log(max(snow, 0.01))
            return _lognormal_exceedance(threshold, mu_ln, self._SNOW_SIGMA_LN)

        if contract_type == "precipitation":
            precip = getattr(forecast, "precip_sum_in", None)
            if precip is None or precip <= 0:
                return 0.05 if threshold <= 0.1 else 0.02
            mu_ln = math.log(max(precip, 0.01))
            return _lognormal_exceedance(threshold, mu_ln, self._PRECIP_SIGMA_LN)

        if contract_type == "wind_speed":
            wind = getattr(forecast, "wind_speed_max_mph", None)
            if wind is None:
                return None
            z = (wind - threshold) / self._WIND_SIGMA_MPH
            return _normal_cdf(z)

        return None


# ---------------------------------------------------------------------------
# Composite price feed — delegates to multiple domain feeds
# ---------------------------------------------------------------------------


class CompositePaperPriceFeed:
    """Combines multiple domain price feeds into one.

    The crypto PaperPriceFeed and WeatherPaperPriceFeed have different
    interfaces (async vs sync).  This composite normalizes both behind
    a single ``update_prices`` / ``update`` surface so the factory and
    LiveTrader can treat them uniformly.
    """

    def __init__(self, feeds: list) -> None:
        self._feeds = feeds

    def update_prices(self, contract_ids: list[str]) -> None:
        """Sync dispatch to all child feeds."""
        for feed in self._feeds:
            try:
                if hasattr(feed, "update_prices"):
                    feed.update_prices(contract_ids)
            except Exception:
                logger.debug(
                    "Composite feed: child %s failed",
                    type(feed).__name__,
                    exc_info=True,
                )

    async def update(self, contract_ids: list[str]) -> None:
        """Async dispatch — calls async feeds with await, sync feeds directly."""
        for feed in self._feeds:
            try:
                if hasattr(feed, "update"):
                    await feed.update(contract_ids)
                elif hasattr(feed, "update_prices"):
                    feed.update_prices(contract_ids)
            except Exception:
                logger.debug(
                    "Composite feed: child %s failed",
                    type(feed).__name__,
                    exc_info=True,
                )

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """Delegate refresh to feeds that support it (crypto)."""
        for feed in self._feeds:
            if hasattr(feed, "refresh_assets"):
                try:
                    await feed.refresh_assets(assets)
                except Exception:
                    logger.debug(
                        "Composite feed: refresh failed for %s",
                        type(feed).__name__,
                        exc_info=True,
                    )


# ---------------------------------------------------------------------------
# Economics base rate pricing
# ---------------------------------------------------------------------------

# Historical average probabilities for macro contract types.
# Used instead of flat 50c when no live market data is available.
ECONOMICS_BASE_RATES: dict[str, int] = {
    "KXRATECUTCOUNT": 55,  # Fed rate cut count — moderate probability in easing cycle
    "KXCPI": 52,  # CPI above/below threshold — near coin flip historically
    "KXGDP": 58,  # GDP growth — positive growth most quarters
    "KXPAYROLLS": 55,  # Payrolls above threshold — slight positive bias
}


def get_economics_init_price(contract_id: str) -> int:
    """Return a realistic initial price for an economics contract.

    Uses historical base rates for known contract types.
    Returns 50 for unknown types.
    """
    upper = contract_id.upper()
    for prefix, base_price in ECONOMICS_BASE_RATES.items():
        if upper.startswith(prefix):
            return base_price
    return 50


# ---------------------------------------------------------------------------
# Model-based initial pricing
# ---------------------------------------------------------------------------


def model_init_price(registry: DomainRegistry, contract_id: str) -> int:
    """Use the domain model to derive an initial price for a paper contract.

    Asks the registry for the model that handles this contract, then calls
    ``model.predict()`` to get a probability.  Falls back to 50 if the
    model or context is unavailable.

    Passes the domain prediction context (OHLCV prices, spot, supplementary
    feeds) exactly like the per-cycle directional path, so the model isn't
    starved at startup — without it crypto's ``_predict_ml`` saw
    ``prices=NoneType`` and logged the alarming ``$97000 hardcoded`` /
    ``no price data`` warnings once per contract at every (re)start. Cosmetic
    (the seed is overwritten by the first ``PaperPriceFeed.update``) but the
    spam made the dashboard look broken.
    """
    try:
        metadata = registry.parse_contract(contract_id, require_healthy=True)
        if metadata is None:
            return 50

        model = registry.get_model_for_contract(contract_id, require_healthy=True)
        if model is None:
            return 50

        plugin = registry.get_plugin(contract_id, require_healthy=True)
        context = plugin.get_prediction_context(metadata) if plugin else {}
        prob = model.predict(contract_id, metadata, **context)
        if prob is None:
            return 50

        return max(1, min(99, round(float(prob) * 100)))
    except Exception:
        logger.debug("model_init_price fallback for %s", contract_id, exc_info=True)
        return 50


# ---------------------------------------------------------------------------
# Kalshi price feed — real market prices for non-crypto domains
# ---------------------------------------------------------------------------


class CompositePriceFeed:
    """Combines multiple price feeds (e.g. crypto BS + Kalshi real prices)."""

    def __init__(self, *feeds: Any) -> None:
        self._feeds = feeds

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        for feed in self._feeds:
            await feed.refresh_assets(assets)

    async def update(self, contract_ids: list[str]) -> None:
        for feed in self._feeds:
            await feed.update(contract_ids)


class KalshiPriceFeed:
    """Updates PaperMarketClient prices from real Kalshi market data.

    Unlike PaperPriceFeed (crypto-only, uses BS from spot), this fetches
    actual last-trade prices from the Kalshi API for any domain (NHL, MLB,
    weather, economics). This creates realistic paper trading: the full model
    predicts probability, compares to real market prices, and only trades
    when edge exceeds the cost threshold.
    """

    def __init__(
        self,
        paper_client: PaperMarketClient,
        kalshi_client: Any,
    ) -> None:
        self._paper = paper_client
        self._kalshi = kalshi_client
        self._failures: dict[str, int] = {}

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """No-op — Kalshi contracts don't have underlying assets to refresh."""

    async def update(self, contract_ids: list[str]) -> None:
        """Fetch real prices from Kalshi and update paper client."""
        import asyncio

        for contract_id in contract_ids:
            if self._failures.get(contract_id, 0) >= 3:
                continue  # skip persistently failing contracts
            try:
                md = await self._kalshi.get_market_data(contract_id)
                price = md.last_price_cents
                if 1 <= price <= 99:
                    self._paper.set_price(contract_id, price)
                    self._failures.pop(contract_id, None)
            except Exception as exc:
                self._failures[contract_id] = self._failures.get(contract_id, 0) + 1
                if self._failures[contract_id] >= 3:
                    # The contract is skipped for the life of the process from here on: its
                    # paper mid freezes, so say so with the reason (a KalshiPayloadError is
                    # a venue-shape signal, not a transient fetch failure; #2473 K9).
                    logger.warning(
                        "Kalshi price feed: skipping %s for the rest of this process after "
                        "%d failures; last: %r",
                        contract_id,
                        self._failures[contract_id],
                        exc,
                    )
                elif self._failures[contract_id] <= 1:
                    logger.debug("Kalshi price fetch failed for %s", contract_id)
            # Kalshi rate limit: ~10 req/s
            await asyncio.sleep(0.12)


def _futures_root(contract_id: str) -> str | None:
    """Strip a futures contract's trailing month-code + 2-digit year.

    ``NGN26`` → ``NG``, ``MESM26`` → ``MES``, ``6EU26`` → ``6E``. Returns None for
    anything that doesn't end in ``<letter><2-digits>`` (e.g. a Kalshi id), so a
    misrouted non-futures contract is skipped rather than mispriced.
    """
    if len(contract_id) >= 3 and contract_id[-3].isalpha() and contract_id[-2:].isdigit():
        return contract_id[:-3]
    return None


class FuturesPriceFeed:
    """Prices futures paper contracts from the continuous-settle parquet.

    The futures TSMOM books trade real-dollar CME contracts (NG ~322¢, ES ~754950¢),
    which the 50¢ binary default and the KalshiPriceFeed (Kalshi lists no futures)
    cannot price — so the books froze: every order rested forever against a degenerate
    50¢ book and nothing filled. Each cycle this feed, for every root present in the
    active contracts, resolves the current front-month (the same FuturesContractRegistry
    the TSMOM strategy uses) and registers-or-updates that contract in the paper client
    as ``real_dollar`` at the latest ``adjusted_settle_cents`` from
    ``data/futures/<ROOT>_continuous.parquet``.

    Fixes both failure modes at once: the degenerate 50¢ price AND the stale static
    config contract (the config pins ``VXM26`` but the strategy emits the rolled
    front-month ``VXN26``), self-maintaining across monthly/quarterly rolls.
    """

    def __init__(
        self,
        paper_client: PaperMarketClient,
        *,
        registry: Any = None,
        parquet_dir: str = "data/futures",
        half_spread_cents: int = 0,
        as_of: date | None = None,
    ) -> None:
        from sibyl.markets.futures_registry import FuturesContractRegistry

        self._paper = paper_client
        self._registry = registry or FuturesContractRegistry()
        self._parquet_dir = Path(parquet_dir)
        self._half_spread = half_spread_cents
        self._as_of = as_of  # test override; None → today
        self._registered: set[str] = set()
        self._warned: set[str] = set()  # debounce: one WARNING per (kind, root)
        # Held contracts past their last trading day, as of the last update().
        self.quarantined_contract_ids: set[str] = set()

    def _warn_once(self, key: str, msg: str, *args: Any) -> None:
        # A frozen futures book that emits nothing is the exact bug #26 retires, so a
        # root that can't price must be observable — but only once per process, not
        # every poll cycle.
        if key not in self._warned:
            self._warned.add(key)
            logger.warning(msg, *args)

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """No-op — futures prices come from the parquet, not an asset feed."""

    async def update(self, contract_ids: list[str]) -> None:
        """Register/update the front-month (and any held live contract) at the real settle.

        A contract past its last trading day is halted instead, and a held one carried
        at cost.
        """
        settle: dict[str, int | None] = {}

        def latest(root: str | None) -> int | None:
            if not root:
                return None
            if root not in settle:
                settle[root] = self._read_settle(root)
            return settle[root]

        roots = {r for cid in contract_ids if (r := _futures_root(cid))}
        handled: set[str] = set()
        # 1. The CURRENT front-month of each active root — this is what the strategy
        #    actually trades, so registering it fixes the stale-config "not registered".
        for root in sorted(roots):
            cid = self._front_month_contract(root)
            price = latest(root)
            if cid is not None and price is not None:
                self._apply(cid, price)
                handled.add(cid)
        # 2. Any other passed contract (e.g. a held live back month) at its root's
        #    settle. NOT a contract past its last trading day: the root's settle is
        #    today's front-month price, not that contract's (#2479 D2). It is halted
        #    FIRST: no order on it may fill, and set_price would sweep its resting
        #    orders at the new mark. A held one is then carried at cost; an unheld one
        #    is left alone.
        quarantined: set[str] = set()
        cost: dict[str, int] | None = None
        for cid in contract_ids:
            if cid in handled:
                continue
            if _futures_root(cid) is not None and self._is_expired(cid):
                self._paper.halt_contract(cid)
                if cost is None:
                    cost = {
                        p.contract_id: int(p.avg_entry_cents)
                        for p in await self._paper.get_positions()
                    }
                if cost.get(cid, 0) > 0:
                    self._quarantine(cid, cost[cid])
                    quarantined.add(cid)
                elif cid in cost:
                    # Held with no usable cost. One the client does not list at all is
                    # the client/tracker divergence tripwire's to report, not this one.
                    self._warn_once(
                        f"nocost:{cid}",
                        "futures quarantine: held %s is past its last trading day but its "
                        "cost is %d¢; not carried at cost, its mark is left as it is",
                        cid,
                        cost[cid],
                    )
                continue
            price = latest(_futures_root(cid))
            if price is not None:
                self._apply(cid, price)
        self.quarantined_contract_ids = quarantined

    def _is_expired(self, contract_id: str) -> bool:
        """Past its last trading day by the registry's own rule. Undatable → False."""
        from sibyl.trading.futures.contract_expiry import is_expired

        try:
            return is_expired(self._registry, contract_id, self._today()) is True
        except Exception:
            # Same stance as _front_month_contract: a registry that cannot answer
            # leaves the contract priced as before, loudly, rather than freezing it.
            self._warn_once(
                f"expiry:{contract_id}",
                "futures expiry check failed for %s; priced as a live contract",
                contract_id,
            )
            return False

    def _quarantine(self, contract_id: str, cost_cents: int) -> None:
        """Carry a held, expired contract at its average entry: about zero unrealized P&L.

        Nothing is booked (no fill, ledger row or realized P&L). Only the mark moves,
        and the unrealized P&L derived from it; both are recomputed every cycle, so
        reverting this restores the old marks on the next one. Real-dollar, so it is
        never the 50¢ binary boot seed. The futures settler does not close a halted
        contract at this mark; a provenance final settlement restates it (the rest of
        #2479 D2).

        About zero, not zero: the cost is the paper client's whole-cent average entry,
        while the tracker values each FIFO lot. At boot the client takes the tracker's
        FIFO average, floored: under 1¢ a contract is left (VXV26 -11 carried at 1590
        keeps +7¢). A partial reduction earlier in the same process leaves more, since
        the client keeps its average where the FIFO drops the oldest lot (buy 1000, buy
        2000, sell 1 is carried at 1500 against a 2000 lot: -500¢) until a restart.
        """
        self._warn_once(
            f"quarantine:{contract_id}",
            "futures quarantine: held %s is past its last trading day; carried at "
            "cost %d¢ (about zero unrealized), not re-marked at the front-month settle, "
            "until a final settlement restates it (#2479 D2)",
            contract_id,
            cost_cents,
        )
        self._apply(contract_id, cost_cents)

    def _front_month_contract(self, root: str) -> str | None:
        try:
            inst = self._registry.front_month(root, as_of=self._today())
            return f"{root}{inst.contract_month}"
        except Exception:
            # Unknown root (specs not synced) or no active contract — a fixable
            # deploy-host misconfig that would otherwise re-freeze the book silently.
            self._warn_once(
                f"front:{root}",
                "futures front-month resolution failed for %s — contract not "
                "registered real_dollar; this root's paper book stays frozen",
                root,
            )
            return None

    def _today(self) -> date:
        return self._as_of if self._as_of is not None else datetime.now(UTC).date()

    def _read_settle(self, root: str) -> int | None:
        path = self._parquet_dir / f"{root}_continuous.parquet"
        if not path.is_file():
            # cleanup_models has been known to wipe data/futures/*.parquet — surface
            # the missing settle rather than letting the book re-freeze silently.
            self._warn_once(
                f"settle:{root}",
                "futures settle parquet missing for %s (%s) — book stays at 50¢",
                root,
                path,
            )
            return None
        try:
            import pandas as pd

            df = pd.read_parquet(path, columns=["adjusted_settle_cents"])
            if df.empty:
                self._warn_once(f"settle:{root}", "futures settle parquet empty for %s", root)
                return None
            val = int(df["adjusted_settle_cents"].iloc[-1])
            if val <= 0:
                self._warn_once(
                    f"settle:{root}", "futures settle non-positive for %s: %d", root, val
                )
                return None
            return val
        except Exception:
            self._warn_once(f"settle:{root}", "futures settle read failed for %s", root)
            logger.warning("futures settle read failed for %s", root, exc_info=True)
            return None

    def _apply(self, contract_id: str, price_cents: int) -> None:
        # Decide register-vs-update off the client's ACTUAL state, not an in-process
        # set: if the contract is unregistered OR registered as binary (e.g. the 50¢
        # LiveTrader refresh seed re-wrote our real_dollar market), (re)register it
        # real_dollar so set_price can't silently clamp the real price to 99¢.
        if self._paper.is_real_dollar(contract_id):
            self._paper.set_price(contract_id, price_cents)
        else:
            self._paper.register_contract(
                contract_id,
                mid_price_cents=price_cents,
                real_dollar=True,
                half_spread_cents=self._half_spread,
                domain="futures",
            )
            self._registered.add(contract_id)
