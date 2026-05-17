"""Parquet-backed continuous-series fetcher for TSMOM (ADR-003 Phase 1).

Expected layout::

    data/futures/<ROOT>_continuous.parquet

Each parquet has at least the columns ``observation_date`` (date),
``adjusted_settle_cents`` (int), ``raw_settle_cents`` (int), and
``front_month`` (str) — same shape as
:class:`sibyl.markets.continuous_series.ContinuousPoint`.

The fetcher is intentionally minimal: read once per call, return None
when the parquet is missing (TSMOM treats None as "no data, no signal"
which keeps the systemd unit alive while the data pipeline catches up).
The fuller continuous-series build pipeline (rolling, back-adjustment,
gap detection) lives in ``markets/continuous_series.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date
from pathlib import Path

from sibyl.markets.continuous_series import ContinuousPoint

logger = logging.getLogger(__name__)

ContinuousSeriesFetcher = Callable[[str], list[ContinuousPoint] | None]


def build_parquet_series_fetcher(base_dir: Path) -> ContinuousSeriesFetcher:
    """Return a fetcher closure over ``base_dir/<ROOT>_continuous.parquet``."""

    def _fetch(root: str) -> list[ContinuousPoint] | None:
        path = base_dir / f"{root}_continuous.parquet"
        if not path.exists():
            logger.debug("futures.series: missing parquet for %s at %s", root, path)
            return None
        try:
            import pyarrow.parquet as pq
        except ImportError:
            logger.warning("futures.series: pyarrow not installed; series unavailable")
            return None

        table = pq.read_table(path)
        rows = table.to_pylist()
        out: list[ContinuousPoint] = []
        for row in rows:
            obs = row["observation_date"]
            if not isinstance(obs, date):
                # parquet may surface as ISO string; coerce.
                obs = date.fromisoformat(str(obs))
            out.append(
                ContinuousPoint(
                    observation_date=obs,
                    adjusted_settle_cents=int(row["adjusted_settle_cents"]),
                    raw_settle_cents=int(row.get("raw_settle_cents", row["adjusted_settle_cents"])),
                    front_month=str(row.get("front_month", "")),
                ),
            )
        # TSMOM expects date-ascending order.
        out.sort(key=lambda p: p.observation_date)
        return out or None

    return _fetch
