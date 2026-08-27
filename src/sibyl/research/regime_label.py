"""macro_v1 — an exogenous, point-in-time, fail-closed market-regime label.

Exists to key research verdicts by the conditions they were decided under, so a
failure in one regime does not silently retire an idea that only fails there.

Three properties are load-bearing:

* **Exogenous.** Computed from FRED macro observables, never from the series
  under test. The in-repo alternatives (``hmm_regime``, ``VolPercentileRegime``)
  are fit on the series they classify, which makes them useless as a
  conditioning variable for a model trained on those same series.
* **Point-in-time.** ``VIXCLS`` for day D is stamped ``D 00:00`` but is D's
  CLOSE, published ~21:15 UTC, and ``MacroDataProvider.latest_value`` filters
  ``timestamp <= as_of`` INCLUSIVELY. Reading ``as_of = D`` therefore leaks up
  to ~21 hours. This module reads one business day earlier.
* **Fail-closed.** Unmeasurable is ``None`` with a reason, never a bucket.
  ``alpha_event_ledger.regime_id`` holds 1,113,233 rows of the literal ``1``
  because a missing signal silently became "neutral"; that is the failure this
  module refuses to repeat.

Design: ``docs/superpowers/specs/2026-08-27-research-verdicts-design.md`` §5.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sibyl.domains.shared.macro_provider import MacroDataProvider

MACRO_V1_TAXONOMY = "macro_v1"

#: Domains where a macro risk regime is a meaningful conditioning variable.
#: Sports and weather outcomes are not driven by credit spreads; labelling them
#: would manufacture a correlation the reader would then act on. See spec §5.
APPLICABLE_DOMAINS = frozenset({"equities", "crypto", "futures", "economics"})

#: The two GATING series. Both must be present and fresh or the label is NULL.
_VIX = "VIXCLS"
_OAS = "BAMLH0A0HYM2"

#: Curve slope, RECORDED for later analysis but NON-GATING — its absence must
#: never suppress a label. ``MacroDataProvider.ALL_FRED_SERIES`` does not include
#: ``T10Y2Y`` (it carries ``DGS10`` and ``DGS2`` separately), so ``load()`` never
#: returns it even where the parquet exists on disk. An earlier revision required
#: it and therefore returned ``regime_inputs_missing`` for every date in history;
#: the units guard caught that. T10Y2Y is by definition DGS10 - DGS2, so it is
#: derived when absent and simply omitted when neither source is available.
_CURVE = "T10Y2Y"
_CURVE_LONG = "DGS10"
_CURVE_SHORT = "DGS2"

# UNITS, verified against the stored parquet on 2026-08-27 (2020-01-02 onward):
#   VIXCLS       index points; observed 11.86-82.69, p10/p50/p90 13.74/18.92/29.58
#   BAMLH0A0HYM2 PERCENT (NOT basis points); observed 2.59-10.87, p50 3.54
# An earlier draft used 350/500 "bps"; against percent units that cut is never
# reached and every day would label risk_on. The units guard in
# tests/integration/research/test_regime_label_real_data.py is what stops that
# from being re-introduced silently.
MACRO_V1_VIX_CALM = 16.0
MACRO_V1_VIX_STRESS = 26.0
MACRO_V1_OAS_CALM = 3.25
MACRO_V1_OAS_STRESS = 4.75

#: Fractional band around every cut point that resolves to NULL rather than
#: flipping. Without it the same idea lands in different cells on adjacent days
#: purely from cut-point flicker, which is a partition-shopping surface.
#:
#: SIZED EMPIRICALLY, not guessed. Swept over the real stored series
#: (2020-06-01 .. 2026-03-05, n=2103 days, equities):
#:
#:     band    NULL%    flips/yr
#:     0.000    1.1%       20.0
#:     0.005    5.6%       17.5
#:     0.010   11.4%       15.1   <- chosen
#:     0.020   21.9%       11.3
#:     0.030   32.1%       10.2
#:     0.050   50.4%        6.4
#:
#: An earlier draft used 0.05, which voided HALF of all history to cut the flip
#: rate from 20/yr to 6.4/yr — a bad trade for an archive whose whole purpose is
#: coverage. 0.01 keeps ~89% of days labelled while still removing a quarter of
#: the flicker. test_label_coverage_floor guards this from silently regressing.
#:
#: Changing this constant changes what a label MEANS, so it requires a new
#: taxonomy version (macro_v2) once any row has been written under macro_v1.
#: Safe to change now only because Phase 1 wires no writers.
MACRO_V1_HYSTERESIS = 0.01


@dataclass(frozen=True)
class RegimeVerdict:
    """The label plus everything needed to audit or re-derive it.

    ``label is None`` and ``asof is None`` are always set together, matching the
    ``research_verdicts_regime_pair_ck`` CHECK constraint.
    """

    label: str | None
    reason: str
    asof: date | None
    inputs: dict[str, float] = field(default_factory=dict)
    inputs_hash: str | None = None
    taxonomy: str = MACRO_V1_TAXONOMY


def _unmeasurable(reason: str) -> RegimeVerdict:
    return RegimeVerdict(label=None, reason=reason, asof=None)


def _prev_business_day(d: date) -> date:
    """One business day before *d* (weekends only; holidays are not modelled).

    Holidays are deliberately out of scope: landing on a market holiday yields
    the previous available observation via ``latest_value``'s ``<=`` filter,
    which is correct behaviour, not a gap.
    """
    step = d - timedelta(days=1)
    while step.weekday() >= 5:  # 5=Sat, 6=Sun
        step -= timedelta(days=1)
    return step


def _within_band(value: float, cut: float) -> bool:
    return abs(value - cut) <= abs(cut) * MACRO_V1_HYSTERESIS


def _axis(value: float, calm: float, stress: float) -> str | None:
    """One axis's vote, or None if non-finite or inside a hysteresis band.

    The non-finite check is FIRST and is load-bearing. Every comparison against
    NaN is False, so without it ``_axis(nan, ...)`` falls through every branch
    and returns ``"neutral"`` — a NaN silently becoming a real bucket, which is
    precisely the ``alpha_event_ledger.regime_id = 1`` failure this module
    exists to prevent. FRED series do carry gaps.
    """
    if not math.isfinite(value):
        return None
    if _within_band(value, calm) or _within_band(value, stress):
        return None
    if value < calm:
        return "risk_on"
    if value > stress:
        return "risk_off"
    return "neutral"


def _hash_inputs(inputs: dict[str, float], asof: date) -> str:
    payload = json.dumps(
        {"asof": asof.isoformat(), "taxonomy": MACRO_V1_TAXONOMY, "inputs": inputs},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_macro_v1(
    # dict, not Mapping: MacroDataProvider.latest_value is typed for dict and
    # load() returns one, so widening here only breaks the call it feeds.
    macro: dict[str, Any] | None,
    *,
    decision_date: date,
    domain: str,
    staleness_days: int = 7,
) -> RegimeVerdict:
    """Label the macro risk regime as of one business day before *decision_date*.

    Returns a NULL-label verdict with a reason for: an inapplicable domain,
    missing series, stale series, or an input sitting inside a hysteresis band.
    """
    if domain not in APPLICABLE_DOMAINS:
        return _unmeasurable("regime_not_applicable")

    asof = _prev_business_day(decision_date)
    asof_ts = datetime(asof.year, asof.month, asof.day, tzinfo=UTC)

    values: dict[str, float] = {}
    for series in (_VIX, _OAS):
        value = MacroDataProvider.latest_value(macro, series, asof_ts)
        if value is None:
            return _unmeasurable("regime_inputs_missing")
        # A NaN reaches here as a real float. Reject it at ingestion as well as
        # in _axis, so it can never be recorded in `inputs` either.
        if not math.isfinite(float(value)):
            return _unmeasurable("regime_inputs_missing")
        values[series] = float(value)

    # Non-gating context: recorded when available, never a reason to fail.
    curve = MacroDataProvider.latest_value(macro, _CURVE, asof_ts)
    if curve is None:
        long_end = MacroDataProvider.latest_value(macro, _CURVE_LONG, asof_ts)
        short_end = MacroDataProvider.latest_value(macro, _CURVE_SHORT, asof_ts)
        if long_end is not None and short_end is not None:
            curve = float(long_end) - float(short_end)
    if curve is not None and math.isfinite(float(curve)):
        values[_CURVE] = float(curve)

    # Staleness: the newest observation at or before as_of must be recent. A
    # series that stopped updating months ago still returns a value from
    # latest_value's `<=` filter, so freshness has to be checked separately.
    for series in (_VIX, _OAS):
        df = (macro or {}).get(series)
        if df is None or len(df) == 0:
            return _unmeasurable("regime_inputs_missing")
        recent = df[df["timestamp"] <= asof_ts]
        if recent.empty:
            return _unmeasurable("regime_inputs_missing")
        # .max(), not .iloc[-1]: "latest" must be time-maximal, not positional.
        # An unsorted frame would otherwise make freshness depend on row order.
        last = recent["timestamp"].max()
        try:
            last_ts = last.to_pydatetime()
            if last_ts.tzinfo is None:
                last_ts = last_ts.replace(tzinfo=UTC)
            # total_seconds(), not .days: timedelta.days floors toward -inf, so
            # a 23h-old observation and a 1h-in-the-future one both report 0/-1
            # rather than the real age.
            age_days = (asof_ts - last_ts).total_seconds() / 86_400.0
        except (AttributeError, TypeError, ValueError):
            return _unmeasurable("regime_inputs_missing")
        if age_days > staleness_days:
            return _unmeasurable("regime_inputs_stale")

    vix_vote = _axis(values[_VIX], MACRO_V1_VIX_CALM, MACRO_V1_VIX_STRESS)
    oas_vote = _axis(values[_OAS], MACRO_V1_OAS_CALM, MACRO_V1_OAS_STRESS)
    if vix_vote is None or oas_vote is None:
        return _unmeasurable("regime_boundary")

    label = vix_vote if vix_vote == oas_vote else "neutral"
    return RegimeVerdict(
        label=label,
        reason="ok",
        asof=asof,
        inputs=values,
        inputs_hash=_hash_inputs(values, asof),
    )
