"""The crypto hunt's block length L* (crypto hunt plan §2, superseded by §8 A1/A2): the
PRE-REGISTERED estimators and decision rule behind ``crypto_block``'s ``block_h``.

Pure functions: rows in, numbers out; no I/O, no network, no database. The TRAIN-only file
reader is ``scripts/hunt/crypto_block_rho.py``.

WHY. A cluster is the statistical unit every hunt gate counts. If consecutive clusters are
dependent, the gates over-count evidence. A small L means more clusters and a shorter forward
run, so the choice of L is exactly where a hopeful bias would enter. This module fixes the
estimators, the thresholds and the tie-breaks BEFORE any TRAIN read, and the TRAIN
measurement then picks L.

THE UNIT. One value per hourly event (plan §8 A6: hourlies only; an event closing at the 17:00
ET daily slot is excluded and counted). Each value is outcome-bearing (§8 A1: a two-sided or a
YES-only event mean cancels the outcome):

- ``z``: the PIT residual. At the fixed lead (:data:`LEAD_S` before the venue close; the last
  candle at or before it, per rung), each held rung's mid (YES bid + YES ask) / 2 forms the
  market-implied distribution (normalised to sum 1). With the rungs in strike order and ``w``
  the winning rung, ``u = mass below w + mass(w) / 2``; ``z = Φ⁻¹(u)`` (location error).
- ``a = |z|`` (scale / volatility error: §2's |return| autocorrelation says this one carries
  across hours).
- four fixed reference strategies, one taker trade per event at the lead quote, net cents of
  ``100·won − ask − kalshi_fee_cents(ask, 1) − buffer`` (the harness's own ``trade_pnl_cents``
  at size 1): ``yes_modal`` (YES on the highest-mass rung), ``no_modal`` (NO on it),
  ``yes_up2`` / ``yes_dn2`` (YES on the rung two positions above / below the median rung, the
  first rung whose cumulative mass reaches 1/2).

The held rungs are the backfill's outcome-blind ±K band around the prior event's value (#2738),
not the full ladder, so the winner can lie outside them: then ``u`` is 0 (below every held
rung) or 1 (above), and is clipped to [:data:`U_CLIP`, 1 − :data:`U_CLIP`] before Φ⁻¹. Such
events are counted (``winner_below_band`` / ``winner_above_band``). A missing bid counts as 0
and a missing ask as 100 in a mid (the venue's own bounds); a strategy needs a real quote on its
side and an ask strictly inside (0, 100), else that event has no value for it.

THE BOOTSTRAP (one scheme for every bound; tau's #2739 review: a bound must come from a
bootstrap that respects the dependence it tests). The resampling unit is the ET calendar day,
drawn as a CIRCULAR MOVING-BLOCK bootstrap: each replicate concatenates runs of
:data:`MBB_BLOCK_DAYS` consecutive days (28, so most of a 7-day window or a lag <= 7 lies inside
one run; a 7-day run would break nearly every 7-day window at a join and bias the cross-day
statistics toward independence), starting at uniform days, wrapping past the last day, cut to
the span's length. :data:`N_BOOT` replicates from :data:`SEED`, the SAME replicates for every
quantity, every L and every gate. A within-day statistic (a sum of per-day terms) reads a
replicate as each day's draw count; a cross-day statistic reads it as the resampled day order.
Every upper bound is the :data:`UPPER_Q` quantile of the replicates (the upper end of a
two-sided 90% interval, the plan's ρ̂ + 1.645·SE).

THE ESTIMATORS (each per quantity; values are centred by their (series, quantity) mean, and a
block's value is the SUM of its events' centred values):

1. Same-hour cross-series: corr(BTC hour h, ETH hour h). Reported, not a gate (the partition
   pools BTC and ETH, dro/tau; the 0.866 spot correlation makes pooling the safe side).
2. Cross-hour: corr(hour h, hour h + k), k = 1..6, both series summed. Reported, not a gate.
3. Batch means, THE GATE: for each L in :data:`ELIGIBLE_L`, the lag-1 correlation of
   consecutive L-hour blocks (aligned to ET midnight; block 24/L − 1 of one day and block 0 of
   the next are consecutive), upper-bounded as above.
4. The design effect, ALSO A GATE (§8 A2): over complete ET days (every block present),
   ``Var(day sum) / Σ_b Var(block b)``; independent blocks give 1.
5. The CROSS-DAY MULTIPLIER κ (tau's #2739 review and power ruling): checks 3 and 4 cannot
   see dependence BETWEEN ET days, and every day-keyed partition, L=24 included, treats days
   as independent. Independence cannot be PROVEN from ~520 days (a binary bound refused i.i.d.
   data 8 of 8 times), so the cross-day dependence is MEASURED instead, as a conservative
   variance multiplier. On each quantity's series of ET-day sums, the variance ratio
   ``VR(m) = Var(m-day sum) / (m · Var(day sum))`` (overlapping windows of m consecutive days,
   all present) for m in :data:`VR_WINDOWS` (7 and 14: VR(14) weights lags 1-13, so a weekly
   echo is in it). κ = the MAX over quantities and windows of the upper bounds, floored at
   :data:`KAPPA_FLOOR`.

THE DECISION RULE (pre-registered; amended by tau's #2739 review and power ruling before any
TRAIN look; the forward duration never enters it). Every gate takes the MAX over the
quantities (each must pass; never a mean) and needs at least :data:`MIN_DAYS` days.

- κ is undefined (a bound on too few days) or κ > :data:`KAPPA_CAP`: ``UNCERTIFIED_CROSS_DAY``.
  NO L certifies, 24 included, and there is no fallback.
- Otherwise L passes when its lag-1 upper bound is <= :data:`RHO_BOUND` AND its design-effect
  upper bound is <= :data:`DE_BOUND`. L* is the smallest L that passes AND whose every coarser
  L shows no POINT evidence of dependence (lag-1 point <= :data:`RHO_BOUND` and design-effect
  point <= :data:`DE_BOUND`): a tripwire for evidence the other gates miss, not a requirement
  that the coarsest, least-powered checks clear an upper bound (tau's ruling: that refused
  i.i.d. data 14 of 16 times at TRAIN's length). The design effect at L* already carries the
  covariance of every pair of blocks within a day; cross-day structure, the 23h -> 0h pair
  included, is κ's. ``CERTIFIED``; none: ``UNCERTIFIED_NO_L``. L = 1 is not eligible.
- A certified map pins ``block_h`` = L*, κ and ``de_ub`` = DE_ub(L*) (the max over quantities
  of L*'s design-effect upper bound, floored at 1). The measured dependence is CHARGED, not
  just accepted: a crypto charge counts ``n_eff = n_clusters / (κ · DE_ub)`` against the
  cluster floor and inflates its SE by ``√(κ · DE_ub)``
  (:func:`hunt_clusters.variance_inflation`, :func:`hunt_clusters.effective_clusters`,
  :func:`hunt_clusters.inflated_se`).

KNOWN LIMITS. Dependence with memory beyond ~14 days is not estimable from TRAIN, so the guard
against it is holdout plus forward temporal separation. The partition is fixed on these
reference quantities; a rule's own correlation can be higher (the sd guard is the backstop,
plan §2). The lead is one instant, so a rule trading earlier sees a different ladder.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from statistics import NormalDist
from typing import Any

import numpy as np
import numpy.typing as npt

from sibyl.civil import Basis, civil_day
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import hunt_clusters, hunt_crypto_terms
from sibyl.research.crypto_backfill import dollars_to_cents_exact
from sibyl.research.hunt import SLIPPAGE_BUFFER_CENTS

#: The lead: the ladder is read at the last candle at or before close - LEAD_S (30 min).
LEAD_S = 1800
ELIGIBLE_L = hunt_clusters.ELIGIBLE_BLOCK_H
RHO_BOUND = 0.10
DE_BOUND = 1.2
#: The cross-day multiplier κ: the variance ratios over these windows (days), floored, capped.
VR_WINDOWS = (7, 14)
#: The bootstrap quantile κ's VR bounds are read at: CALIBRATED, not nominal (tau's #2739
#: coverage review). At TRAIN's length the moving-block bootstrap's spread is ~0.89 of VR's
#: true sampling spread, so a nominal 0.95 percentile covered only 0.86-0.91, and the basic
#: (reflected) and BC bounds 0.82-0.93, and the 0.975 percentile 0.89-0.93. The 0.99
#: percentile covers 0.93-0.95 at D=522 for day AR(1) phi in {0, 0.2, 0.3}, VR(7) and VR(14)
#: (400 runs a cell, 2000 replicates; the calibration test pins >= 0.92).
KAPPA_UPPER_Q = 0.99
KAPPA_FLOOR = hunt_clusters.KAPPA_FLOOR
KAPPA_CAP = hunt_clusters.KAPPA_CAP
#: DE_ub(L*) is floored like κ before it is charged (a design effect below 1 credits nothing).
DE_FLOOR = hunt_clusters.DE_UB_FLOOR
#: The moving-block bootstrap's run length, in days (>= 7, tau's review; module docstring).
MBB_BLOCK_DAYS = 28
STATUS_CERTIFIED = "CERTIFIED"
STATUS_CROSS_DAY = "UNCERTIFIED_CROSS_DAY"
STATUS_NO_L = "UNCERTIFIED_NO_L"
#: The bootstrap quantile an upper bound is read at (the top of a two-sided 90% interval).
UPPER_Q = 0.95
N_BOOT = 2000
SEED = 20261028
#: The fewest days (with a pair; complete days for the design effect; present days for the
#: cross-day gate) a bound counts on.
MIN_DAYS = 30
U_CLIP = 0.001
CROSS_HOUR_LAGS = (1, 2, 3, 4, 5, 6)
STRATEGIES = ("yes_modal", "no_modal", "yes_up2", "yes_dn2")
QUANTITIES = ("z", "a", *STRATEGIES)

_NORMAL = NormalDist()
Floats = npt.NDArray[np.float64]
#: Day-draw weights per bootstrap row (counts; float64 in :func:`measure`, converted once).
Weights = npt.NDArray[np.int64] | npt.NDArray[np.float64]


@dataclass(frozen=True)
class EventObs:
    """One hourly event's values (a quantity it has no value for is absent)."""

    event_ticker: str
    series: str
    close: datetime  # the venue close, in ET
    values: Mapping[str, float]
    #: "winner_below_band" / "winner_above_band" when the winner lay outside the held rungs
    band: str | None = None

    @property
    def day(self) -> date:
        """The ET date of the venue close (the split's and the partition's day)."""
        return civil_day(self.close, Basis.KALSHI_ET)


# ── one event ─────────────────────────────────────────────────────────────────────────────


def _dec(value: Any) -> Decimal | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        d = Decimal(value)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


@dataclass(frozen=True)
class _Rung:
    ticker: str
    strike_type: str
    floor: Decimal | None
    cap: Decimal | None
    result: str

    @property
    def order(self) -> tuple[int, Decimal]:
        if self.strike_type == "less":
            return (0, self.cap if self.cap is not None else Decimal(0))
        return (1, self.floor if self.floor is not None else Decimal(0))

    def holds(self, v: Decimal) -> bool:
        if self.strike_type == "between":
            return self.floor is not None and self.cap is not None and self.floor <= v <= self.cap
        if self.strike_type == "less":
            return self.cap is not None and v < self.cap
        return self.floor is not None and v > self.floor


def _rungs(markets: Sequence[Mapping[str, Any]]) -> list[_Rung] | str:
    out = []
    for m in markets:
        st = m.get("strike_type")
        if st not in ("between", "less", "greater"):
            return "bad_strike"
        r = _Rung(str(m["ticker"]), st, _dec(m.get("floor_strike")), _dec(m.get("cap_strike")),
                  str(m.get("result") or ""))  # fmt: skip
        if (st in ("between", "greater") and r.floor is None) or (
            st in ("between", "less") and r.cap is None
        ):
            return "bad_strike"
        out.append(r)
    out.sort(key=lambda r: r.order)
    return out


def _winner(rungs: Sequence[_Rung], markets: Sequence[Mapping[str, Any]]) -> int | str:
    """The winning rung's index; -1 below every held rung, len(rungs) above; or a census
    reason."""
    if any(r.result not in ("yes", "no") for r in rungs):
        return "unsettled"
    yes = [i for i, r in enumerate(rungs) if r.result == "yes"]
    if len(yes) > 1:
        return "multiple_yes"
    if yes:
        return yes[0]
    values = {v for m in markets if (v := _dec(m.get("expiration_value"))) is not None}
    if len(values) != 1:
        return "no_outcome"
    (v,) = values
    if any(r.holds(v) for r in rungs):
        return "result_mismatch"
    first, last = rungs[0], rungs[-1]
    if first.strike_type == "between" and first.floor is not None and v < first.floor:
        return -1
    if last.strike_type == "between" and last.cap is not None and v > last.cap:
        return len(rungs)
    return "winner_in_gap"


def _quote(c: Mapping[str, Any]) -> tuple[int | None, int | None, float] | None:
    """(yes bid cents or None, yes ask cents or None, mid cents) of one candle's close."""
    bid_s, ask_s = c.get("yes_bid_close_dollars"), c.get("yes_ask_close_dollars")
    if not isinstance(bid_s, str) or not isinstance(ask_s, str):
        return None
    try:
        bid_d, ask_d = Decimal(bid_s) * 100, Decimal(ask_s) * 100
    except InvalidOperation:
        return None
    has_bid, has_ask = c.get("has_bid") is True, c.get("has_ask") is True
    mid = (float(bid_d if has_bid else 0) + float(ask_d if has_ask else 100)) / 2
    bid = ask = None
    try:
        bid = dollars_to_cents_exact(bid_s) if has_bid else None
    except ValueError:
        pass  # a sub-cent bid trades nothing here; the mid still counts
    try:
        ask = dollars_to_cents_exact(ask_s) if has_ask else None
    except ValueError:
        pass
    return bid, ask, mid


def _pnl(ask: int | None, won: bool) -> float | None:
    if ask is None or not 0 < ask < 100:
        return None
    return float(100 * won - ask - kalshi_fee_cents(ask, 1) - SLIPPAGE_BUFFER_CENTS)


def event_obs(
    markets: Sequence[Mapping[str, Any]], candles: Iterable[Mapping[str, Any]]
) -> EventObs | str:
    """One event's :class:`EventObs` from its stored market rows and candle rows, or the
    census reason it has none."""
    if not markets:
        return "no_markets"
    events = {m.get("event_ticker") for m in markets}
    closes = {m.get("close_time") for m in markets}
    if len(events) != 1 or len(closes) != 1:
        return "mixed_event"
    (event,), (close_raw,) = events, closes
    close = hunt_clusters.close_et(close_raw)
    if close is None or not isinstance(event, str):
        return "no_close"
    if hunt_crypto_terms.is_daily_slot(markets[0]):
        return "daily_slot"
    rungs = _rungs(markets)
    if isinstance(rungs, str):
        return rungs
    w = _winner(rungs, markets)
    if isinstance(w, str):
        return w
    lead = int(close.timestamp()) - LEAD_S
    last: dict[str, Mapping[str, Any]] = {}
    for c in candles:
        t, tk = c.get("end_period_ts"), c.get("ticker")
        if not isinstance(t, int) or t > lead or not isinstance(tk, str):
            continue
        if tk not in last or t > int(last[tk]["end_period_ts"]):
            last[tk] = c
    quotes = []
    for r in rungs:
        q = _quote(last[r.ticker]) if r.ticker in last else None
        if q is None:
            return "no_quote_at_lead"
        quotes.append(q)
    total = sum(q[2] for q in quotes)
    if total <= 0:
        return "empty_ladder"
    mass = [q[2] / total for q in quotes]
    if w < 0:
        u = 0.0
    elif w >= len(rungs):
        u = 1.0
    else:
        u = sum(mass[:w]) + mass[w] / 2
    z = _NORMAL.inv_cdf(min(max(u, U_CLIP), 1 - U_CLIP))
    values: dict[str, float] = {"z": z, "a": abs(z)}
    modal = max(range(len(mass)), key=lambda i: (mass[i], -i))  # ties: the lowest rung
    cum, median = 0.0, len(mass) - 1
    for i, p in enumerate(mass):
        cum += p
        if cum >= 0.5:
            median = i
            break
    picks = {"yes_modal": ("yes", modal), "no_modal": ("no", modal),
             "yes_up2": ("yes", median + 2), "yes_dn2": ("yes", median - 2)}  # fmt: skip
    for name, (side, i) in picks.items():
        if not 0 <= i < len(rungs):
            continue
        bid, ask, _ = quotes[i]
        no_ask = None if bid is None else 100 - bid
        pnl = _pnl(ask, w == i) if side == "yes" else _pnl(no_ask, w != i)
        if pnl is not None:
            values[name] = pnl
    band = "winner_below_band" if w < 0 else "winner_above_band" if w >= len(rungs) else None
    series = str(markets[0].get("series") or event.split("-")[0])
    return EventObs(event, series, close, values, band)


# ── the panels ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Panel:
    """Block sums of centred values: ``x[q]`` is (days, 24 / L), NaN where a block has no
    event with a value for ``q``."""

    first_day: date
    n_days: int
    blocks: int
    x: Mapping[str, Floats]


def _centred(obs: Sequence[EventObs]) -> list[dict[str, float]]:
    sums: dict[tuple[str, str], list[float]] = {}
    for o in obs:
        for q, v in o.values.items():
            sums.setdefault((o.series, q), []).append(v)
    means = {k: sum(v) / len(v) for k, v in sums.items()}
    return [{q: v - means[(o.series, q)] for q, v in o.values.items()} for o in obs]


def panel(
    obs: Sequence[EventObs],
    block_h: int,
    *,
    series: str | None = None,
    span: tuple[date, date] | None = None,
) -> Panel:
    """The (day, block) panel of ``obs`` (only ``series``'s events when given) at ``block_h``,
    over ``span`` (default: the events' own first..last ET day)."""
    if 24 % block_h:
        raise ValueError(f"block_h {block_h} does not divide 24")
    if not obs:
        raise ValueError("no events")
    return _panel(_prepare(obs, span), block_h, series=series)


@dataclass(frozen=True)
class _Prepared:
    """``obs`` centred ONCE (:func:`_centred`) and indexed: each event's day offset from
    ``lo``, its ET close hour and series, and per quantity the events that have it (in
    ``obs`` order) with their centred values. Every panel of one measurement reads it."""

    lo: date
    n_days: int
    day: Ints
    hour: Ints
    series: npt.NDArray[np.str_]
    values: Mapping[str, tuple[Ints, Floats]]


def _prepare(obs: Sequence[EventObs], span: tuple[date, date] | None) -> _Prepared:
    days = [o.day for o in obs]
    lo, hi = span or (min(days), max(days))
    cvs = _centred(obs)
    values = {}
    for q in QUANTITIES:
        idx = [i for i, cv in enumerate(cvs) if q in cv]
        values[q] = (np.asarray(idx, dtype=np.int64),
                     np.asarray([cvs[i][q] for i in idx], dtype=np.float64))  # fmt: skip
    return _Prepared(
        lo, (hi - lo).days + 1,
        np.asarray([(d - lo).days for d in days], dtype=np.int64),
        np.asarray([o.close.hour for o in obs], dtype=np.int64),
        np.asarray([o.series for o in obs]),
        values,
    )  # fmt: skip


def _panel(prep: _Prepared, block_h: int, *, series: str | None = None) -> Panel:
    """The panel of :func:`panel` from a :class:`_Prepared`. Each cell is the SUM of its
    events' centred values accumulated in ``obs`` order from 0.0 (``np.add.at`` is
    sequential; 0.0 + v is v exactly), so it is bit-for-bit the event-by-event sum; a cell
    no event reaches is NaN."""
    blocks = 24 // block_h
    x = {}
    for q in QUANTITIES:
        idx, v = prep.values[q]
        if series is not None:
            keep = prep.series[idx] == series
            idx, v = idx[keep], v[keep]
        cell = (prep.day[idx], prep.hour[idx] // block_h)
        acc = np.zeros((prep.n_days, blocks))
        hits = np.zeros((prep.n_days, blocks), dtype=np.int64)
        np.add.at(acc, cell, v)
        np.add.at(hits, cell, 1)
        x[q] = np.where(hits > 0, acc, np.nan)
    return Panel(prep.lo, prep.n_days, blocks, x)


# ── the bootstrap ─────────────────────────────────────────────────────────────────────────


Ints = npt.NDArray[np.int64]


def day_order(n_days: int, n_boot: int = N_BOOT, seed: int = SEED,
              block: int = MBB_BLOCK_DAYS) -> Ints:  # fmt: skip
    """Row 0: the days in order (the point estimate); rows 1..n_boot: a circular moving-block
    bootstrap of the days (module docstring, THE BOOTSTRAP), each row ``n_days`` long."""
    rng = np.random.default_rng(seed)
    runs = -(-n_days // block)
    starts = rng.integers(0, n_days, size=(n_boot, runs))
    rows = ((starts[:, :, None] + np.arange(block)) % n_days).reshape(n_boot, -1)[:, :n_days]
    return np.vstack([np.arange(n_days, dtype=np.int64)[None, :], rows.astype(np.int64)])


def day_counts(order: Ints) -> Ints:
    """Each replicate's draw count per day (a within-day statistic's weights)."""
    n_rep, n_days = order.shape
    counts = np.zeros((n_rep, n_days), dtype=np.int64)
    np.add.at(counts, (np.repeat(np.arange(n_rep), n_days), order.reshape(-1)), 1)
    return counts


def day_weights(n_days: int, n_boot: int = N_BOOT, seed: int = SEED) -> Ints:
    """:func:`day_counts` of :func:`day_order`."""
    return day_counts(day_order(n_days, n_boot, seed))


@dataclass(frozen=True)
class Bound:
    """A point estimate, its bootstrap upper bound, and the days it rests on."""

    point: float | None
    upper: float | None
    n_days: int
    n: int

    def ok(self, limit: float) -> bool:
        return self.upper is not None and self.n_days >= MIN_DAYS and self.upper <= limit

    def record(self) -> dict[str, Any]:
        return {"point": self.point, "upper": self.upper, "n_days": self.n_days, "n": self.n}


def _bound(values: Floats, n_days_used: int, n: int, q: float = UPPER_Q) -> Bound:
    point = float(values[0]) if math.isfinite(values[0]) else None
    boot = values[1:][np.isfinite(values[1:])]
    if point is None or boot.size < 0.99 * (values.size - 1):
        return Bound(point, None, n_days_used, n)
    return Bound(point, float(np.quantile(boot, q)), n_days_used, n)


def _corr(a: Floats, b: Floats, day: npt.NDArray[np.int64], n_days: int,
          w: Weights) -> Bound:  # fmt: skip
    ok = np.isfinite(a) & np.isfinite(b)
    a, b, day = a[ok], b[ok], day[ok]
    stats = np.stack([np.bincount(day, weights=s, minlength=n_days)
                      for s in (np.ones_like(a), a, b, a * a, b * b, a * b)], axis=1)  # fmt: skip
    n, sa, sb, saa, sbb, sab = (w @ stats).T
    with np.errstate(divide="ignore", invalid="ignore"):
        cov = sab - sa * sb / n
        va, vb = saa - sa * sa / n, sbb - sb * sb / n
        r = np.where((n >= 3) & (va > 0) & (vb > 0), cov / np.sqrt(va * vb), np.nan)
    return _bound(r, int(np.unique(day).size), int(a.size))


def lag_corr(x: Floats, lag: int, w: Weights) -> Bound:
    """The lag-``lag`` correlation of the time-ordered blocks of ``x`` (days x blocks; the
    last block of a day precedes the first of the next), each pair dated by its first block."""
    n_days, blocks = x.shape
    flat = x.reshape(-1)
    day = (np.arange(flat.size - lag) // blocks).astype(np.int64)
    return _corr(flat[:-lag], flat[lag:], day, n_days, w)


def same_cell_corr(x: Floats, y: Floats, w: Weights) -> Bound:
    """corr(x, y) over the cells both have (same day, same block)."""
    n_days, blocks = x.shape
    day = (np.arange(x.size) // blocks).astype(np.int64)
    return _corr(x.reshape(-1), y.reshape(-1), day, n_days, w)


def design_effect(x: Floats, w: Weights) -> Bound:
    """``Var(day sum) / Σ_b Var(block b)`` over the complete days of ``x``."""
    n_days, blocks = x.shape
    full: npt.NDArray[np.bool_] = np.asarray(np.isfinite(x).all(axis=1))
    xs = np.where(full[:, None], x, 0.0)
    one = full.astype(np.float64)
    s = xs.sum(axis=1)
    stats = np.column_stack([one, s, s * s, xs, xs * xs])
    agg = w @ stats
    n = agg[:, 0]
    with np.errstate(divide="ignore", invalid="ignore"):
        var_s = (agg[:, 2] - agg[:, 1] ** 2 / n) / (n - 1)
        sb, sbb = agg[:, 3 : 3 + blocks], agg[:, 3 + blocks :]
        var_b = ((sbb - sb**2 / n[:, None]) / (n[:, None] - 1)).sum(axis=1)
        de = np.where((n >= 3) & (var_b > 0), var_s / var_b, np.nan)
    return _bound(de, int(full.sum()), int(full.sum()))


def _masked_var(v: Floats, ok: npt.NDArray[np.bool_]) -> tuple[Floats, Floats]:
    """Per-row sample variance of ``v`` over ``ok``, and the per-row count."""
    n = ok.sum(axis=1).astype(np.float64)
    v0 = np.where(ok, v, 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        mean = v0.sum(axis=1) / n
        var = ((v0 * v0).sum(axis=1) - n * mean * mean) / (n - 1)
    return var, n


def variance_ratio(y: Floats, order: Ints, window: int) -> Bound:
    """``Var(window-day sum) / (window · Var(day sum))`` of the day series ``y`` (NaN: no
    value that day), over overlapping windows of consecutive days, all present."""
    return variance_ratios(y, order, (window,))[window]


def variance_ratios(y: Floats, order: Ints, windows: Sequence[int]) -> dict[int, Bound]:
    """:func:`variance_ratio` at each of ``windows``, from ONE gather of the replicates and
    one cumulative sum (the same arithmetic per window)."""
    ys = y[order]
    ok = np.isfinite(ys)
    zero = np.zeros((ys.shape[0], 1))
    cs = np.hstack([zero, np.cumsum(np.where(ok, ys, 0.0), axis=1)])
    cn = np.hstack([zero, np.cumsum(ok, axis=1)])
    var_d, _ = _masked_var(ys, ok)
    present = int(np.isfinite(y).sum())
    out = {}
    for window in windows:
        sums = cs[:, window:] - cs[:, :-window]
        full = (cn[:, window:] - cn[:, :-window]) == window
        var_w, n_w = _masked_var(sums, full)
        with np.errstate(divide="ignore", invalid="ignore"):
            vr = np.where((n_w >= 3) & (var_d > 0), var_w / (window * var_d), np.nan)
        out[window] = _bound(vr, present, int(n_w[0]), KAPPA_UPPER_Q)
    return out


def cross_day(y: Floats, order: Ints) -> dict[str, Any]:
    """One quantity's VR bounds and its κ (the max upper bound; None if any is undefined or
    rests on fewer than :data:`MIN_DAYS` days)."""
    vrs = variance_ratios(y, order, VR_WINDOWS)
    ups = [b.upper if b.upper is not None and b.n_days >= MIN_DAYS else None for b in vrs.values()]
    kappa = None if None in ups else max(u for u in ups if u is not None)
    return {"vr": {str(m): b.record() for m, b in vrs.items()}, "kappa": kappa}


def kappa_of(per_q: Mapping[str, Mapping[str, Any]]) -> float | None:
    """κ: the MAX over quantities, floored at :data:`KAPPA_FLOOR`; None if any is undefined."""
    ks: list[float | None] = [v["kappa"] for v in per_q.values()]
    if not ks or None in ks:
        return None
    return max(KAPPA_FLOOR, *(float(k) for k in ks if k is not None))


def choose_l(passes: Mapping[int, bool], no_evidence: Mapping[int, bool]) -> int | None:
    """The smallest L in :data:`ELIGIBLE_L` that passes its own UPPER bounds (``passes``) while
    EVERY coarser L shows no POINT evidence of dependence (``no_evidence``), or None. A missing
    verdict is a failure."""
    for i, block_h in enumerate(ELIGIBLE_L):
        coarser = ELIGIBLE_L[i + 1 :]
        if passes.get(block_h, False) and all(no_evidence.get(c, False) for c in coarser):
            return block_h
    return None


def _max_or_none(values: Iterable[float | None]) -> float | None:
    vals = list(values)
    return None if not vals or None in vals else max(v for v in vals if v is not None)


# ── the rule ──────────────────────────────────────────────────────────────────────────────


def measure(obs: Sequence[EventObs], *, n_boot: int = N_BOOT, seed: int = SEED) -> dict[str, Any]:
    """Every estimator and the pre-registered L*, as a JSON-able report."""
    if not obs:
        raise ValueError("no events: nothing to measure")
    prep = _prepare(obs, None)  # each event's ET day, computed once
    lo, n_days = prep.lo, prep.n_days
    hi = date.fromordinal(lo.toordinal() + n_days - 1)
    order = day_order(n_days, n_boot, seed)
    w = day_counts(order).astype(np.float64)  # once, not in each of ~130 products
    days = _panel(prep, 24)
    cross = {q: cross_day(days.x[q][:, 0], order) for q in QUANTITIES}
    kappa = kappa_of(cross)
    cross_ok = kappa is not None and kappa <= KAPPA_CAP
    by_l: dict[str, Any] = {}
    for block_h in ELIGIBLE_L:
        p = _panel(prep, block_h)
        per_q: dict[str, Any] = {}
        passes = True
        for q in QUANTITIES:
            rho, de = lag_corr(p.x[q], 1, w), design_effect(p.x[q], w)
            per_q[q] = {"lag1": rho.record(), "design_effect": de.record(),
                        "passes": rho.ok(RHO_BOUND) and de.ok(DE_BOUND)}  # fmt: skip
            passes = passes and per_q[q]["passes"]
        uppers = [v["lag1"]["upper"] for v in per_q.values()]
        rho_point = _max_or_none(v["lag1"]["point"] for v in per_q.values())
        de_point = _max_or_none(v["design_effect"]["point"] for v in per_q.values())
        by_l[str(block_h)] = {
            "passes": passes,
            # no POINT evidence of dependence at this L (what a FINER L needs of it)
            "no_evidence": rho_point is not None
            and rho_point <= RHO_BOUND
            and de_point is not None
            and de_point <= DE_BOUND,
            "rho_max_point": rho_point,
            "rho_max_upper": None if None in uppers else max(uppers),
            "de_max_point": de_point,
            "de_max_upper": _max_or_none(v["design_effect"]["upper"] for v in per_q.values()),
            "quantities": per_q,
        }
    l_star = None
    if cross_ok:
        l_star = choose_l({int(k): v["passes"] for k, v in by_l.items()},
                          {int(k): v["no_evidence"] for k, v in by_l.items()})  # fmt: skip
    if not cross_ok:
        status = STATUS_CROSS_DAY
    else:
        status = STATUS_NO_L if l_star is None else STATUS_CERTIFIED
    de_ub = None
    if l_star is not None:
        de_ub = max(DE_FLOOR, by_l[str(l_star)]["de_max_upper"])
    hourly = {s: _panel(prep, 1, series=s) for s in sorted({o.series for o in obs})}
    pooled = _panel(prep, 1)
    cross_series: dict[str, Any] = {}
    if len(hourly) == 2:
        (_, a), (_, b) = hourly.items()
        cross_series = {q: same_cell_corr(a.x[q], b.x[q], w).record() for q in QUANTITIES}
    cross_hour = {str(k): {q: lag_corr(pooled.x[q], k, w).record() for q in QUANTITIES}
                  for k in CROSS_HOUR_LAGS}  # fmt: skip
    return {
        "rule": {
            "eligible_l": list(ELIGIBLE_L),
            "rho_bound": RHO_BOUND,
            "design_effect_bound": DE_BOUND,
            "vr_windows": list(VR_WINDOWS),
            "kappa_floor": KAPPA_FLOOR,
            "kappa_cap": KAPPA_CAP,
            "bootstrap": f"circular moving-block over ET days, runs of {MBB_BLOCK_DAYS}",
            "mbb_block_days": MBB_BLOCK_DAYS,
            "upper_quantile": UPPER_Q,
            "n_boot": n_boot,
            "seed": seed,
            "min_days": MIN_DAYS,
            "lead_s": LEAD_S,
            "u_clip": U_CLIP,
            "quantities": list(QUANTITIES),
            "buffer_c": SLIPPAGE_BUFFER_CENTS,
        },
        "span": {"first_day": lo.isoformat(), "last_day": hi.isoformat(), "n_days": n_days},
        "n_events": {s: sum(o.series == s for o in obs) for s in sorted({o.series for o in obs})},
        "n_values": {q: sum(q in o.values for o in obs) for q in QUANTITIES},
        "by_l": by_l,
        "status": status,
        "l_star": l_star,
        "certified": status == STATUS_CERTIFIED,
        "kappa": kappa if l_star is not None else None,
        "de_ub": de_ub,
        "variance_inflation": (
            None
            if l_star is None or kappa is None
            else hunt_clusters.variance_inflation(kappa, de_ub)  # type: ignore[arg-type]
        ),
        "cross_day": {"kappa_measured": kappa, "passes": cross_ok, "quantities": cross},
        "same_hour_cross_series": cross_series,
        "cross_hour": cross_hour,
    }
