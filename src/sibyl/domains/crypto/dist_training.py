"""Sample construction + walk-forward folds for the S4 distributional challenger.

Pure(-ish) helpers behind ``scripts/train_crypto_dist_v1.py``, split out so the
as-of discipline and the fold/embargo arithmetic are unit-testable without a
gmk data store.

As-of discipline
----------------

Every feature row for decision time ``t`` is computed from data strictly at or
before ``t``: :func:`build_decision_row` passes ``as_of=t`` into
``CryptoFeatureExtractor.extract`` (which itself filters
``prices[timestamp <= as_of]``) and slices every supplementary frame to
``timestamp <= t``. The leakage unit test asserts the resulting feature vector
is byte-identical whether or not future bars exist in the input frame
(truncate-and-compare).

Target
------

``y = ln(close[t + h] / close[t])`` — the log-return to the settle-time proxy
(OHLCV close at the event hour). Never raw prices. The proxy is validated
against actual Kalshi settled outcomes from ``alpha_event_ledger`` where
available (:func:`validate_settle_proxy`), with the tracking-error rate
reported in the eval output (panel requirement).

Walk-forward
------------

Rolling train window → predict the next window, strict chronological embargo:
a sample participates in TRAINING only if its **settle time** (``as_of + h``)
falls inside the train window, and in TEST only if its decision time is at
least ``embargo`` (= max horizon) after the train window's end. No sample can
straddle the boundary in either direction.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

#: Pre-registered horizons (hours ahead of the decision bar) — the Kalshi
#: crypto ladder cadences the challenger will shadow (hourly + daily events).
DEFAULT_HORIZONS_HOURS: tuple[int, ...] = (1, 6, 24)

#: Tolerance when matching the settle bar to ``as_of + h`` on a gappy grid.
SETTLE_MATCH_TOLERANCE = timedelta(minutes=30)


# ── per-row construction ──────────────────────────────────────────────────


def _slice_asof(df: pd.DataFrame | None, as_of_ts: pd.Timestamp) -> pd.DataFrame | None:
    if df is None or df.empty:
        return None
    return df[df["timestamp"] <= as_of_ts]


def build_decision_row(
    *,
    extractor: Any,
    prices: pd.DataFrame,
    asset: str,
    as_of: datetime,
    horizon_hours: int,
    funding_rates: pd.DataFrame | None = None,
    open_interest: pd.DataFrame | None = None,
    iv: pd.DataFrame | None = None,
    macro: dict[str, pd.DataFrame] | None = None,
    cross_asset_prices: pd.DataFrame | None = None,
) -> dict[str, Any] | None:
    """One (asset, decision-time, horizon) feature row with a log-return target.

    Features are computed from data strictly at/before ``as_of`` — supplying a
    ``prices`` frame that extends past ``as_of`` changes nothing except making
    the target computable (the extractor and every supplementary slice filter
    on ``timestamp <= as_of``). Returns ``None`` when the spot bar or the
    settle bar can't be resolved.

    The synthetic contract metadata pins ``strike = spot`` (moneyness = 0) —
    the geometry features are NOT model inputs (see
    ``dist_model.GEOMETRY_FEATURES``) so the pin only keeps the extractor's
    contract block well-defined.
    """
    from sibyl.domains.base import ContractMetadata

    as_of_ts = pd.Timestamp(as_of)
    past = prices[prices["timestamp"] <= as_of_ts]
    if past.empty:
        return None
    spot_row = past.iloc[-1]
    spot = float(spot_row["close"])
    if spot <= 0 or not math.isfinite(spot):
        return None

    settle_ts = as_of_ts + pd.Timedelta(hours=horizon_hours)
    future = prices[prices["timestamp"] >= settle_ts]
    y: float | None = None
    if not future.empty:
        settle_bar = future.iloc[0]
        if abs(settle_bar["timestamp"] - settle_ts) <= SETTLE_MATCH_TOLERANCE:
            settle_price = float(settle_bar["close"])
            if settle_price > 0 and math.isfinite(settle_price):
                y = float(np.log(settle_price / spot))

    expiry = as_of + timedelta(hours=horizon_hours)
    meta = ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=f"DIST-{asset}-{as_of_ts.isoformat()}-{horizon_hours}h",
        extra={
            "asset": asset,
            "strike": spot,  # moneyness = 0 pin; geometry excluded from inputs
            "expiry_year": expiry.year,
            "expiry_month": expiry.month,
            "expiry_day": expiry.day,
        },
    )
    iv_slice = _slice_asof(iv, as_of_ts)
    implied_vol = None
    if iv_slice is not None and not iv_slice.empty:
        implied_vol = float(iv_slice.iloc[-1]["vol"])

    features = extractor.extract(
        past,
        meta,
        as_of,
        funding_rates=_slice_asof(funding_rates, as_of_ts),
        open_interest=_slice_asof(open_interest, as_of_ts),
        implied_vol=implied_vol,
        macro=({k: v[v["timestamp"] <= as_of_ts] for k, v in macro.items()} if macro else None),
        cross_asset_prices=_slice_asof(cross_asset_prices, as_of_ts),
    )
    row: dict[str, Any] = dict(features)
    row["asset"] = asset
    row["as_of"] = as_of_ts.to_pydatetime()
    row["horizon_hours"] = int(horizon_hours)
    row["spot"] = spot
    row["y_log_return"] = y
    return row


def build_dist_samples(
    *,
    store: Any,
    extractor: Any,
    interval: str,
    assets: list[str],
    horizons_hours: tuple[int, ...] = DEFAULT_HORIZONS_HOURS,
    stride_bars: int = 1,
    warmup_bars: int = 750,
    progress_cb: Any = None,
) -> pd.DataFrame:
    """Build the distributional training panel from the OHLCV parquet store.

    One row per (asset, decision bar, horizon). Feature extraction is hoisted
    per timestamp (features are horizon-invariant except the cheap contract
    block, and geometry features aren't model inputs anyway) — only the target
    varies per horizon. Rows whose settle bar is missing keep
    ``y_log_return = NaN`` and are dropped.
    """
    all_rows: list[dict[str, Any]] = []
    macro_series = ["VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF"]
    macro_data: dict[str, pd.DataFrame] = {}
    for sid in macro_series:
        mdf = store.load_macro(sid)
        if not mdf.empty:
            macro_data[sid] = mdf

    all_prices: dict[str, pd.DataFrame] = {}
    for asset in assets:
        df = store.load(asset, interval)
        if not df.empty:
            all_prices[asset] = df.sort_values("timestamp").reset_index(drop=True)

    for asset in assets:
        prices = all_prices.get(asset)
        if prices is None:
            logger.warning("no data for %s, skipping", asset)
            continue
        cross = None
        if asset != "BTC" and "BTC" in all_prices:
            cross = all_prices["BTC"]
        elif asset == "BTC" and "ETH" in all_prices:
            cross = all_prices["ETH"]

        funding = store.load_funding_rates(asset)
        oi = store.load_open_interest(asset)
        iv = store.load_iv(asset)

        n = len(prices)
        idxs = range(warmup_bars, n, stride_bars)
        total = len(idxs)
        for k, i in enumerate(idxs):
            as_of = prices.iloc[i]["timestamp"].to_pydatetime()
            for h in horizons_hours:
                row = build_decision_row(
                    extractor=extractor,
                    prices=prices,
                    asset=asset,
                    as_of=as_of,
                    horizon_hours=h,
                    funding_rates=funding if not funding.empty else None,
                    open_interest=oi if not oi.empty else None,
                    iv=iv if not iv.empty else None,
                    macro=macro_data or None,
                    cross_asset_prices=cross,
                )
                if row is not None and row["y_log_return"] is not None:
                    all_rows.append(row)
            if progress_cb and (k + 1) % 500 == 0:
                progress_cb(asset, k + 1, total)

    if not all_rows:
        return pd.DataFrame()
    result = pd.DataFrame(all_rows)
    core_cols = [c for c in extractor.core_feature_names() if c in result.columns]
    result = result.dropna(subset=core_cols).reset_index(drop=True)
    logger.info("built %d distributional samples", len(result))
    return result


# ── walk-forward folds with settle-time embargo ───────────────────────────


@dataclass(frozen=True)
class WalkForwardFold:
    """One rolling-window fold: [train_start, train_end] → [test_start, test_end]."""

    fold: int
    train_start: pd.Timestamp
    train_end: pd.Timestamp
    test_start: pd.Timestamp
    test_end: pd.Timestamp


def make_walkforward_folds(
    t_min: pd.Timestamp,
    t_max: pd.Timestamp,
    *,
    train_window_days: int = 180,
    test_window_days: int = 28,
    step_days: int = 28,
    embargo_hours: int = max(DEFAULT_HORIZONS_HOURS),
) -> list[WalkForwardFold]:
    """Chronological rolling folds over [t_min, t_max] with an embargo gap.

    ``test_start = train_end + embargo`` so no test decision time can settle
    on information overlapping the train window's settled targets.
    """
    folds: list[WalkForwardFold] = []
    train_start = t_min
    fold = 0
    while True:
        train_end = train_start + pd.Timedelta(days=train_window_days)
        test_start = train_end + pd.Timedelta(hours=embargo_hours)
        test_end = test_start + pd.Timedelta(days=test_window_days)
        if test_start >= t_max:
            break
        folds.append(
            WalkForwardFold(
                fold=fold,
                train_start=train_start,
                train_end=train_end,
                test_start=test_start,
                test_end=min(test_end, t_max),
            )
        )
        fold += 1
        train_start = train_start + pd.Timedelta(days=step_days)
    return folds


def fold_masks(samples: pd.DataFrame, fold: WalkForwardFold) -> tuple[pd.Series, pd.Series]:
    """(train_mask, test_mask) for one fold with settle-time discipline.

    Train rows: decision time inside the train window AND settle time
    (``as_of + horizon``) at/before ``train_end`` — a row whose target
    resolves after the window may not train (it would encode post-window
    information). Test rows: decision time inside the test window.
    """
    as_of = pd.to_datetime(samples["as_of"])
    settle = as_of + pd.to_timedelta(samples["horizon_hours"], unit="h")
    train_mask = (as_of >= fold.train_start) & (settle <= fold.train_end)
    test_mask = (as_of >= fold.test_start) & (as_of < fold.test_end)
    return train_mask, test_mask


# ── settle-price proxy validation vs the alpha_event_ledger ───────────────


@dataclass(frozen=True)
class ProxyValidationResult:
    """Tracking-error report: OHLCV-close proxy vs actual Kalshi settlements."""

    n_checked: int
    n_mismatch: int
    n_unresolvable: int
    note: str = ""

    @property
    def tracking_error_rate(self) -> float | None:
        if self.n_checked == 0:
            return None
        return self.n_mismatch / self.n_checked

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_checked": self.n_checked,
            "n_mismatch": self.n_mismatch,
            "n_unresolvable": self.n_unresolvable,
            "tracking_error_rate": self.tracking_error_rate,
            "note": self.note,
        }


def _proxy_in_bracket(
    proxy_price: float, strike_type: str, floor: float | None, cap: float | None
) -> bool | None:
    if strike_type == "less" and cap is not None:
        return proxy_price <= cap
    if strike_type == "greater" and floor is not None:
        return proxy_price >= floor
    if strike_type == "between" and floor is not None and cap is not None:
        return floor <= proxy_price <= cap
    return None


def validate_settle_proxy(
    ledger_rows: list[dict[str, Any]],
    price_lookup: Any,
) -> ProxyValidationResult:
    """Compare the OHLCV-close settle proxy against real Kalshi settlements.

    ``ledger_rows`` are settled ``alpha_event_ledger`` rows (dicts) carrying
    ``strike_type`` / ``floor_strike`` / ``cap_strike`` / ``outcome`` /
    ``settled_at`` / ``contract_id``. ``price_lookup(asset, ts) → float|None``
    resolves the OHLCV close at the settle hour. For each row we check whether
    the proxy's implied YES/NO for that bracket matches the actual settled
    ``outcome``; the mismatch rate is the proxy's tracking error (reported —
    never hidden — in the eval output).
    """
    n_checked = 0
    n_mismatch = 0
    n_unresolvable = 0
    for row in ledger_rows:
        st = row.get("strike_type")
        outcome = row.get("outcome")
        settled_at = row.get("settled_at")
        contract_id = str(row.get("contract_id") or "")
        asset = _asset_from_contract_id(contract_id)
        if st is None or outcome is None or settled_at is None or asset is None:
            n_unresolvable += 1
            continue
        proxy = price_lookup(asset, settled_at)
        if proxy is None or proxy <= 0:
            n_unresolvable += 1
            continue
        implied = _proxy_in_bracket(
            float(proxy),
            str(st),
            row.get("floor_strike"),
            row.get("cap_strike"),
        )
        if implied is None:
            n_unresolvable += 1
            continue
        n_checked += 1
        if implied != bool(outcome):
            n_mismatch += 1
    return ProxyValidationResult(
        n_checked=n_checked, n_mismatch=n_mismatch, n_unresolvable=n_unresolvable
    )


def _asset_from_contract_id(contract_id: str) -> str | None:
    """Best-effort asset parse from a Kalshi crypto ticker (KXBTC…/KXETH…)."""
    cid = contract_id.upper()
    for asset in ("BTC", "ETH", "SOL", "AVAX", "XRP", "DOGE", "LTC"):
        if asset in cid:
            return asset
    return None
