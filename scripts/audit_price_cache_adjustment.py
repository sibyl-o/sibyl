#!/usr/bin/env python3
# scripts/audit_price_cache_adjustment.py
"""Signature-based split-adjustment auditor for the R-strategy price cache.

**BLOCKING gate for T14-T17** (wave-2 Phase-1 plan, Task 2; spec §4.2). The
volume/microstructure sleeves (`amihud_illiquidity_xsec.R`,
`volume_price_confirm.R`, `dollar_volume_reversal.R`, `vwap_pressure.R`)
multiply price x volume. If the cache holds RAW (unadjusted) bars, a split
date fabricates a -50%-style "return" AND a volume discontinuity on the same
day — the halt-gap guard (`GAP_MAX_CAL_DAYS` in `r_strategies/_common.R`)
does not catch this because the row is present, just wrong.

A bare close-ratio band both false-positives on real crashes and
false-negatives on odd-lot splits (e.g. 3:2). A three-leg signature
((a) ratio match, (b) volume inverse, (c) no retrace) is STILL not enough:
an empirical run of legs (a)-(c) against the real 455-ticker gmk cache
turned up 16 signature hits, and ALL 16 were false positives — every one an
earnings/news CRASH that happens to land near a dyadic ratio, with
naturally elevated volume and no 3-bar bounce (META -25.6% ~= 3/4, TGT
2022-05-18 -24.9% ~= 3/4, SMCI 2024-10-30 -33% ~= 2/3, VTRS, CRWD, ...).
Meanwhile the five KNOWN real splits in that same cache (NVDA 10:1
2024-06-10, SMCI 10:1 2024-10-01, AVGO 10:1 2024-07-15, WMT 3:1 2024-02-26,
CMG 50:1 2024-06-26) all show a close ratio ~= 1.0 — the cache IS already
split-adjusted for these names. Legs (a)-(c) alone cannot tell a crash from
a split because crash volume is ALSO "inverse" to the price move.

A (ticker, date) is flagged as a SPLIT SIGNATURE only when ALL FOUR hold:

  (a) **Ratio match** — the same-day close ratio `close[t] / close[t-1]` is
      within `tolerance` (relative, default +/-1.5%) of one of the dyadic
      split/reverse-split ratios in `SPLIT_RATIOS`.
  (b) **Volume inverse** — the same-day volume ratio `volume[t] / volume[t-1]`
      moves >= `volume_multiplier` (default 2x) in the INVERSE direction: a
      price DROP (ratio < 1, a forward split) requires volume to at least
      double; a price RISE (ratio > 1, a reverse split) requires volume to at
      most halve. A genuine crash/gap has no reason to double same-day
      volume in lockstep with a dyadic price ratio — this is what separates
      a split from an earnings-gap coincidence. In practice this alone is
      NOT sufficient: crash volume is routinely 3-10x, easily clearing this
      bar.
  (c) **No retrace** — the move does not reverse >=50% of itself (in log
      space) within the next `retrace_bars` bars. See `_max_retrace_fraction`
      for the exact definition. This is the crash-bounce discriminator: a
      split is permanent (the "loss" never comes back because there was
      never a real loss), a crash-then-recovery is not. This also isn't
      sufficient alone — several of the 16 empirical false positives never
      bounced (the underlying business was actually impaired).
  (d) **Dollar-volume continuity** — the same-day dollar-volume ratio
      `(close[t] * volume[t]) / (close[t-1] * volume[t-1])` stays within
      `[dollar_volume_low, dollar_volume_high]` (default [0.5, 2.0]). This is
      the discriminator legs (a)-(c) miss and the fix for the 16 empirical
      false positives above: a genuine RAW split keeps price x volume
      roughly continuous — the same shares trade, so a price that halves
      and a reported volume that doubles nets to ~1x $-volume. A crash has
      no such constraint, because it's driven by NEW selling, not an
      accounting artifact of the share count: the TGT 2022-05-18 gap-down
      (close ratio 0.751 ~= 3/4, volume 3.37x) computes to a dollar-volume
      ratio of 0.751 * 3.37 = 2.53x; the SMCI 2024-10-30 crash (close ratio
      0.667 ~= 2/3, volume 10.7x) computes to 0.667 * 10.7 = 7.2x. Both
      clear legs (a)-(c) and are only rejected by leg (d). Leg (d) closes
      all 16 empirical false positives without losing any of the 5 known
      real splits (each ~1.0x dollar-volume ratio by construction).

Extreme moves (close ratio outside `[extreme_low, extreme_high]`, default
[0.5, 2.0]) are separately COUNTED as context — not flagged — regardless of
whether they match a split signature.

Pure detection lives in `detect_split_signatures` (per-ticker DataFrame of
date/close/volume in -> `SeriesAuditResult`); `audit_data_dir` is the thin
impure wrapper that globs `<TICKER>.parquet` files. This is an AUDITOR, not a
gate enforcer: `main()` always exits 0 and prints a report — the BLOCK/PROCEED
decision on T14-T17 is the operator's per the plan (Task 2, Step 3), applied
against the real gmk cache.

    python scripts/audit_price_cache_adjustment.py                       # data/equities/prices
    python scripts/audit_price_cache_adjustment.py --data-dir some/dir
"""

from __future__ import annotations

import argparse
import logging
import math
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

# Dyadic split / reverse-split ratios a same-day close ratio is matched
# against: n-for-1 forward splits (ratio < 1) and 1-for-n reverse splits
# (ratio > 1), plus the odd-lot 2:3 / 3:4 pair (e.g. a 3:2 split -> 2/3).
SPLIT_RATIOS: tuple[float, ...] = (
    1 / 5,
    1 / 4,
    1 / 3,
    1 / 2,
    2 / 3,
    3 / 4,
    3 / 2,
    2.0,
    3.0,
    4.0,
    5.0,
)

RATIO_TOLERANCE = 0.015  # +/-1.5% relative band around a dyadic ratio
VOLUME_INVERSE_MULTIPLIER = 2.0  # same-day volume must move >=2x the inverse way
RETRACE_BARS = 3  # look this many bars forward for a bounce
RETRACE_FRACTION = 0.5  # >=50% log-move retrace disqualifies the signature
EXTREME_LOW = 0.5  # context-only extreme-move band (strictly outside this)
EXTREME_HIGH = 2.0
# Leg (d): same-day dollar-volume ratio must stay in this band. Numerically
# the same [0.5, 2.0] band as EXTREME_LOW/HIGH but a DIFFERENT quantity (this
# gates close*volume continuity, not the close ratio alone) — kept as
# separate named constants so the two bands can be tuned independently.
DOLLAR_VOLUME_LOW = 0.5
DOLLAR_VOLUME_HIGH = 2.0

REQUIRED_COLUMNS = ("date", "close")


@dataclass(frozen=True)
class SplitSignatureHit:
    """One (ticker-implicit, date) row that satisfies all four signature legs."""

    date: str  # ISO date, e.g. "2024-03-15"
    close_ratio: float
    volume_ratio: float
    matched_split_ratio: float
    dollar_volume_ratio: float  # leg (d): (close_t*vol_t)/(close_{t-1}*vol_{t-1})


@dataclass(frozen=True)
class SeriesAuditResult:
    """Audit outcome for one ticker's (date, close, volume) series."""

    signatures: list[SplitSignatureHit]
    extreme_move_count: int
    n_rows: int


def _closest_split_ratio(ratio: float, tolerance: float) -> float | None:
    """Return the `SPLIT_RATIOS` entry closest to `ratio` if within `tolerance`
    (relative to the candidate ratio), else None. The candidates are spaced
    far enough apart that ties are not a practical concern; `best` still picks
    the nearest to be deterministic."""
    best: float | None = None
    best_rel = tolerance
    for sr in SPLIT_RATIOS:
        rel = abs(ratio - sr) / sr
        if rel <= tolerance and (best is None or rel < best_rel):
            best = sr
            best_rel = rel
    return best


def _max_retrace_fraction(closes: list[float], i: int, bars: int) -> float:
    """Max fraction of the log-move `close[i-1] -> close[i]` reversed within
    the next `bars` bars.

    Let `denom = log(close[i-1]) - log(close[i])` — the signed log-move,
    oriented so that a full round-trip back to the pre-move close scores 1.0.
    For each forward bar `close[i+k]` (k = 1..bars, bounded by available data),
    the retrace fraction is:

        frac(k) = (log(close[i+k]) - log(close[i])) / denom

    frac(k) == 1.0 means `close[i+k]` fully closed the gap back to
    `close[i-1]`; 0.0 means no recovery; negative means the price moved
    further AWAY from the pre-move level. This formula is direction-agnostic
    (works identically for a price drop or a price rise) because `denom`
    carries the sign of the original move.

    Returns the MAX frac(k) across the available forward bars (a peak bounce
    inside the window counts, not just the bar-`bars` close) — including
    negative values when every available bar moved further away. Returns 0.0
    ONLY when there are no usable forward bars at all (insufficient trailing
    data to see a bounce: the conservative choice here is to NOT suppress the
    signature, i.e. treat "unknown" as "no retrace observed", since blocking
    on absent future data would make the auditor undecidable near the end of
    the series).
    """
    prev_close = closes[i - 1]
    cur_close = closes[i]
    denom = math.log(prev_close) - math.log(cur_close)
    n = len(closes)
    fracs: list[float] = []
    for k in range(1, bars + 1):
        j = i + k
        if j >= n:
            break
        future_close = closes[j]
        if not (math.isfinite(future_close) and future_close > 0):
            continue
        fracs.append((math.log(future_close) - math.log(cur_close)) / denom)
    return max(fracs) if fracs else 0.0


def detect_split_signatures(
    df: pd.DataFrame,
    *,
    tolerance: float = RATIO_TOLERANCE,
    volume_multiplier: float = VOLUME_INVERSE_MULTIPLIER,
    retrace_bars: int = RETRACE_BARS,
    retrace_fraction: float = RETRACE_FRACTION,
    extreme_low: float = EXTREME_LOW,
    extreme_high: float = EXTREME_HIGH,
    dollar_volume_low: float = DOLLAR_VOLUME_LOW,
    dollar_volume_high: float = DOLLAR_VOLUME_HIGH,
) -> SeriesAuditResult:
    """Detect split-signature dates in one ticker's (date, close, volume) series.

    `df` must carry `date` and `close` columns; `volume` is optional (absent
    or all-NaN volume means the volume-inverse leg (b) — and therefore leg
    (d), which also needs volume — can never confirm, so no signature can be
    flagged for this series — the conservative default). Rows are sorted
    ascending by `date`; non-finite/non-positive closes are dropped before
    ratios are computed (mirrors `rstrat_load_prices`'s sanity filter, so
    day-over-day ratios never divide by a zero/NaN close).

    Leg (d) (dollar-volume continuity) is the empirically-required
    crash-vs-split discriminator: legs (a)-(c) alone flagged 16/16 false
    positives (earnings/news crashes near a dyadic ratio) against the real
    gmk cache. See the module docstring for the full rationale and the
    TGT/SMCI worked examples.
    """
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"audit frame missing required columns: {missing}")

    d = df.copy()
    d["date"] = pd.to_datetime(d["date"])
    if "volume" not in d.columns:
        d["volume"] = float("nan")
    d = d[pd.notna(d["date"]) & pd.notna(d["close"])]
    d = d.sort_values("date").reset_index(drop=True)
    d = d[(d["close"].astype(float) > 0) & d["close"].apply(math.isfinite)]
    d = d.reset_index(drop=True)

    n = len(d)
    if n < 2:
        return SeriesAuditResult(signatures=[], extreme_move_count=0, n_rows=n)

    closes = d["close"].astype(float).tolist()
    volumes = d["volume"].astype(float).tolist()
    dates = d["date"].tolist()

    signatures: list[SplitSignatureHit] = []
    extreme_count = 0

    for i in range(1, n):
        prev_close = closes[i - 1]
        cur_close = closes[i]
        close_ratio = cur_close / prev_close

        if close_ratio < extreme_low or close_ratio > extreme_high:
            extreme_count += 1

        matched = _closest_split_ratio(close_ratio, tolerance)
        if matched is None:
            continue

        prev_vol = volumes[i - 1]
        cur_vol = volumes[i]
        if not (
            math.isfinite(prev_vol) and prev_vol > 0 and math.isfinite(cur_vol) and cur_vol > 0
        ):
            continue  # can't confirm leg (b) without two finite, positive volumes
        volume_ratio = cur_vol / prev_vol

        if matched < 1.0:
            volume_confirms = volume_ratio >= volume_multiplier
        else:
            volume_confirms = volume_ratio <= 1.0 / volume_multiplier
        if not volume_confirms:
            continue

        if _max_retrace_fraction(closes, i, retrace_bars) >= retrace_fraction:
            continue  # crash-bounce discriminator: this reversed itself

        # Leg (d): dollar-volume continuity. A genuine raw split keeps
        # price x volume roughly flat (same shares trade); a crash does not
        # (new selling, not a share-count artifact). Equivalent to
        # (cur_close*cur_vol)/(prev_close*prev_vol) since close_ratio and
        # volume_ratio are each already a same-day ratio.
        dollar_volume_ratio = close_ratio * volume_ratio
        if dollar_volume_ratio < dollar_volume_low or dollar_volume_ratio > dollar_volume_high:
            continue  # crash discriminator: $-volume exploded, this isn't a split

        signatures.append(
            SplitSignatureHit(
                date=dates[i].date().isoformat(),
                close_ratio=close_ratio,
                volume_ratio=volume_ratio,
                matched_split_ratio=matched,
                dollar_volume_ratio=dollar_volume_ratio,
            )
        )

    return SeriesAuditResult(signatures=signatures, extreme_move_count=extreme_count, n_rows=n)


def audit_data_dir(
    data_dir: str | Path,
    *,
    tolerance: float = RATIO_TOLERANCE,
    volume_multiplier: float = VOLUME_INVERSE_MULTIPLIER,
    retrace_bars: int = RETRACE_BARS,
    retrace_fraction: float = RETRACE_FRACTION,
    extreme_low: float = EXTREME_LOW,
    extreme_high: float = EXTREME_HIGH,
    dollar_volume_low: float = DOLLAR_VOLUME_LOW,
    dollar_volume_high: float = DOLLAR_VOLUME_HIGH,
) -> dict[str, SeriesAuditResult]:
    """Audit every `<TICKER>.parquet` under `data_dir`. One unreadable/malformed
    file is skipped (logged) rather than killing the whole audit — mirrors
    `rstrat_load_ohlcv`'s per-name fail-soft contract."""
    results: dict[str, SeriesAuditResult] = {}
    for path in sorted(Path(data_dir).glob("*.parquet")):
        ticker = path.stem
        try:
            df = pd.read_parquet(path)
        except Exception as exc:  # noqa: BLE001 - one bad file must not kill the audit
            logger.warning("audit_price_cache_adjustment: failed to read %s: %s", path, exc)
            continue
        if any(c not in df.columns for c in REQUIRED_COLUMNS):
            logger.warning(
                "audit_price_cache_adjustment: %s missing required columns %s",
                path,
                REQUIRED_COLUMNS,
            )
            continue
        results[ticker] = detect_split_signatures(
            df,
            tolerance=tolerance,
            volume_multiplier=volume_multiplier,
            retrace_bars=retrace_bars,
            retrace_fraction=retrace_fraction,
            extreme_low=extreme_low,
            extreme_high=extreme_high,
            dollar_volume_low=dollar_volume_low,
            dollar_volume_high=dollar_volume_high,
        )
    return results


def format_report(results: dict[str, SeriesAuditResult]) -> str:
    """Render the per-ticker + summary report `main()` prints."""
    lines = [f"audited {len(results)} ticker(s)"]
    flagged = {t: r for t, r in results.items() if r.signatures}
    total_extreme = sum(r.extreme_move_count for r in results.values())

    for ticker in sorted(results):
        r = results[ticker]
        if r.signatures:
            lines.append(
                f"  {ticker}: {len(r.signatures)} split signature(s), "
                f"{r.extreme_move_count} extreme move(s)"
            )
            for hit in r.signatures:
                lines.append(
                    f"    {hit.date}: close_ratio={hit.close_ratio:.4f} "
                    f"volume_ratio={hit.volume_ratio:.2f} "
                    f"dollar_volume_ratio={hit.dollar_volume_ratio:.2f} "
                    f"matched_split_ratio={hit.matched_split_ratio:.4f}"
                )
        elif r.extreme_move_count:
            lines.append(
                f"  {ticker}: 0 split signatures, {r.extreme_move_count} extreme move(s) "
                "(context only)"
            )

    lines.append("")
    if flagged:
        names = ", ".join(sorted(flagged))
        lines.append(
            f"VERDICT: {len(flagged)} ticker(s) show a split signature ({names}) — "
            "cache is likely RAW (unadjusted) for these names."
        )
        lines.append(
            "GATE: T14-T17 volume sleeves BLOCKED pending an operator adjustment decision "
            "(plan Task 2, Step 3)."
        )
    else:
        lines.append(
            f"VERDICT: 0 split signatures across {len(results)} ticker(s) "
            f"({total_extreme} extreme move(s), context only)."
        )
        lines.append(
            "GATE: cache appears split-ADJUSTED — volume sleeves UNBLOCKED (plan T2 gate)."
        )
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default="data/equities/prices")
    ap.add_argument("--tolerance", type=float, default=RATIO_TOLERANCE)
    ap.add_argument("--volume-multiplier", type=float, default=VOLUME_INVERSE_MULTIPLIER)
    ap.add_argument("--retrace-bars", type=int, default=RETRACE_BARS)
    ap.add_argument("--retrace-fraction", type=float, default=RETRACE_FRACTION)
    ap.add_argument("--dollar-volume-low", type=float, default=DOLLAR_VOLUME_LOW)
    ap.add_argument("--dollar-volume-high", type=float, default=DOLLAR_VOLUME_HIGH)
    args = ap.parse_args()

    results = audit_data_dir(
        args.data_dir,
        tolerance=args.tolerance,
        volume_multiplier=args.volume_multiplier,
        retrace_bars=args.retrace_bars,
        retrace_fraction=args.retrace_fraction,
        dollar_volume_low=args.dollar_volume_low,
        dollar_volume_high=args.dollar_volume_high,
    )
    print(format_report(results))
    return 0  # auditor only — the BLOCK/PROCEED gate call is the operator's


if __name__ == "__main__":
    raise SystemExit(main())
