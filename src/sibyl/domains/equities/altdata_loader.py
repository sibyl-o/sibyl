"""Point-in-time loader for Pillar-4 alt-data signals (BLS, AIS, USPTO).

Closes the wedge-4 Potemkin gap: fetchers ran daily but parquet outputs
had no consumer. The trainer now hydrates these signals when
``EquitiesTrainerConfig.use_altdata_features=True`` is set.

Design notes
------------

* All three sources are *country-* or *industry-* wide rather than
  ticker-specific, so a single date→dict cache is shared across the
  ticker loop.
* PIT correctness: we never look ahead. ``signals_for(date)`` returns
  the most-recent observation strictly on or before ``date``.
* Soft-fail: missing parquet, empty dataframe, or schema drift returns
  an empty cache; the extractor's existing NaN defaults take over.
* Feature transforms here are deliberately simple. The fetchers store
  raw monthly observations; this helper computes year-over-year and
  month-over-month changes inline. More sophisticated treatments (e.g.
  PMI normalization, sector-specific deflation) can layer on later
  without changing the loader's interface.

Output keys exactly match :func:`extractor._bls_employment_keys`,
:func:`extractor._ais_shipping_keys`, and
:func:`extractor._uspto_patents_keys` so the extractor's `.get(key, nan)`
pattern picks them up without modification.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)


# Friendly series names emitted by BLSEmploymentFetcher's _DEFAULT_SERIES.
# We intersect against these names rather than hard-coding BLS series IDs
# so the loader doesn't break if BLS rotates their internal IDs.
_BLS_SERIES_QUITS_RATE = "jolts_quits_rate_total"
_BLS_SERIES_OPENINGS = "jolts_openings_total"
_BLS_SERIES_MANUFACTURING = "ces_manufacturing_employees"
_BLS_SERIES_TOTAL_NONFARM = "ces_total_nonfarm_employees"
_BLS_SERIES_UNRATE_PRIME = "lns_unemployment_rate_prime_age"


@dataclass
class AltdataCache:
    """Date-indexed cache of raw values for one alt-data source.

    Frozen once built. Lookup is a backward-fill against ``dates`` —
    we serve the most-recent observation strictly on or before the
    query date so historical training never peeks ahead.
    """

    # Per-feature: sorted list of (date, value) tuples.
    series: dict[str, list[tuple[datetime, float]]] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return all(not v for v in self.series.values()) or not self.series

    def latest_at(self, date: datetime) -> dict[str, float]:
        """Return all features with their most-recent observation ≤ date."""
        out: dict[str, float] = {}
        for feature, ts_values in self.series.items():
            if not ts_values:
                continue
            # Binary search would be tidier; the cache is small (≤ a few
            # hundred entries) so a linear backward scan is fine and
            # avoids the bisect → tuple-key plumbing.
            picked: float | None = None
            for ts, value in ts_values:
                if ts <= date:
                    picked = value
                else:
                    break
            if picked is not None:
                out[feature] = picked
        return out


def _safe_pct_change(now: float | None, then: float | None) -> float | None:
    """((now - then) / then) * 100, returning None if either is missing."""
    if now is None or then is None or then == 0:
        return None
    return (now - then) / then * 100.0


def load_bls_cache(parquet_path: Path) -> AltdataCache:
    """Load BLS long-format parquet → 5 derived feature series.

    Long-format columns: ``date, series_id, series_name, value, period``.
    Output features (from :func:`extractor._bls_employment_keys`):

    * ``bls_jolts_quits_rate`` — latest level
    * ``bls_jolts_openings_yoy_pct`` — YoY pct change
    * ``bls_ces_manufacturing_yoy_pct`` — YoY pct change
    * ``bls_ces_total_nonfarm_mom_pct`` — MoM pct change
    * ``bls_unrate_prime_age_delta`` — delta vs trailing 12-month median
    """
    cache = AltdataCache()
    if not parquet_path.is_file():
        return cache
    try:
        df = pd.read_parquet(parquet_path)
    except Exception:  # noqa: BLE001
        logger.warning("BLS parquet load failed at %s", parquet_path, exc_info=True)
        return cache
    if df.empty:
        return cache
    df["date"] = pd.to_datetime(df["date"], utc=True)
    pivoted = df.pivot_table(
        index="date", columns="series_name", values="value", aggfunc="last"
    ).sort_index()

    # bls_jolts_quits_rate: raw level, no transform.
    if _BLS_SERIES_QUITS_RATE in pivoted.columns:
        cache.series["bls_jolts_quits_rate"] = [
            (idx.to_pydatetime(), float(v))
            for idx, v in pivoted[_BLS_SERIES_QUITS_RATE].dropna().items()
        ]

    # YoY pct change: a value at month t against the value 12 months prior.
    for series_name, feature_key in (
        (_BLS_SERIES_OPENINGS, "bls_jolts_openings_yoy_pct"),
        (_BLS_SERIES_MANUFACTURING, "bls_ces_manufacturing_yoy_pct"),
    ):
        if series_name not in pivoted.columns:
            continue
        s = pivoted[series_name].dropna()
        if len(s) < 13:
            continue
        yoy = s.pct_change(periods=12).dropna() * 100.0
        cache.series[feature_key] = [(idx.to_pydatetime(), float(v)) for idx, v in yoy.items()]

    # MoM pct change: a value at month t against month t-1.
    if _BLS_SERIES_TOTAL_NONFARM in pivoted.columns:
        s = pivoted[_BLS_SERIES_TOTAL_NONFARM].dropna()
        if len(s) >= 2:
            mom = s.pct_change(periods=1).dropna() * 100.0
            cache.series["bls_ces_total_nonfarm_mom_pct"] = [
                (idx.to_pydatetime(), float(v)) for idx, v in mom.items()
            ]

    # Prime-age unrate delta vs trailing-12-month median (a centered baseline).
    if _BLS_SERIES_UNRATE_PRIME in pivoted.columns:
        s = pivoted[_BLS_SERIES_UNRATE_PRIME].dropna()
        if len(s) >= 13:
            baseline = s.rolling(window=12, min_periods=6).median()
            delta = (s - baseline).dropna()
            cache.series["bls_unrate_prime_age_delta"] = [
                (idx.to_pydatetime(), float(v)) for idx, v in delta.items()
            ]

    return cache


def load_ais_cache(parquet_path: Path) -> AltdataCache:
    """Load AIS shipping parquet → 3 aggregate features.

    Long-format columns: ``date, port, metric, value, source``.
    Output features (from :func:`extractor._ais_shipping_keys`):

    * ``ais_total_vessel_count`` — sum across ports of latest vessel_count
    * ``ais_median_dwell_hours`` — median across ports of dwell_hours
    * ``ais_avg_container_backlog_pct`` — mean across ports of backlog_pct

    The fetcher writes a single date per run (port snapshots) so the
    aggregate-then-PIT approach below produces one value per date.
    """
    cache = AltdataCache()
    if not parquet_path.is_file():
        return cache
    try:
        df = pd.read_parquet(parquet_path)
    except Exception:  # noqa: BLE001
        logger.warning("AIS parquet load failed at %s", parquet_path, exc_info=True)
        return cache
    if df.empty:
        return cache
    df["date"] = pd.to_datetime(df["date"], utc=True)

    for metric_filter, agg, feature_key in (
        ("vessel_count", "sum", "ais_total_vessel_count"),
        ("dwell_hours", "median", "ais_median_dwell_hours"),
        ("container_backlog_pct", "mean", "ais_avg_container_backlog_pct"),
    ):
        sub = df[df["metric"] == metric_filter]
        if sub.empty:
            continue
        agg_func = {"sum": "sum", "median": "median", "mean": "mean"}[agg]
        # Snapshot per date by aggregating across ports.
        snap = sub.groupby("date")["value"].agg(agg_func).sort_index()
        cache.series[feature_key] = [
            (idx.to_pydatetime(), float(v)) for idx, v in snap.dropna().items()
        ]
    return cache


def load_uspto_cache(parquet_path: Path) -> AltdataCache:
    """Load USPTO patents parquet → 3 aggregate features.

    Output features (from :func:`extractor._uspto_patents_keys`):

    * ``uspto_total_grants_90d``
    * ``uspto_mean_citations``
    * ``uspto_median_grant_age_days``

    Schema (from USPTOPatentsFetcher._aggregate_grants): one row per
    fetch date with columns ``date, total_grants_90d, mean_citations,
    median_grant_age_days``. Read straight through.
    """
    cache = AltdataCache()
    if not parquet_path.is_file():
        return cache
    try:
        df = pd.read_parquet(parquet_path)
    except Exception:  # noqa: BLE001
        logger.warning("USPTO parquet load failed at %s", parquet_path, exc_info=True)
        return cache
    if df.empty:
        return cache
    df["date"] = pd.to_datetime(df["date"], utc=True)
    df = df.sort_values("date")
    for column, feature_key in (
        ("total_grants_90d", "uspto_total_grants_90d"),
        ("mean_citations", "uspto_mean_citations"),
        ("median_grant_age_days", "uspto_median_grant_age_days"),
    ):
        if column not in df.columns:
            continue
        sub = df.dropna(subset=[column])
        if sub.empty:
            continue
        cache.series[feature_key] = [
            (idx.to_pydatetime(), float(v)) for idx, v in zip(sub["date"], sub[column])
        ]
    return cache


@dataclass
class AltdataBundle:
    """All three caches plus a single PIT API for trainer use."""

    bls: AltdataCache
    ais: AltdataCache
    uspto: AltdataCache

    @classmethod
    def from_root(cls, root: Path) -> AltdataBundle:
        return cls(
            bls=load_bls_cache(root / "bls_employment.parquet"),
            ais=load_ais_cache(root / "ais_shipping.parquet"),
            uspto=load_uspto_cache(root / "uspto_patents.parquet"),
        )

    def signals_for(
        self, date: datetime
    ) -> tuple[dict[str, float] | None, dict[str, float] | None, dict[str, float] | None]:
        """Return (bls, ais, uspto) signal dicts at PIT date.

        Each return value is ``None`` if the corresponding cache had no
        observations at-or-before the date — matching the extractor's
        contract that a missing source equals NaN per feature key.
        """
        return (
            self.bls.latest_at(date) or None,
            self.ais.latest_at(date) or None,
            self.uspto.latest_at(date) or None,
        )

    def is_empty(self) -> bool:
        return self.bls.is_empty() and self.ais.is_empty() and self.uspto.is_empty()
