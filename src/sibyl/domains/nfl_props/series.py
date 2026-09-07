"""Season-scoped allow-list of Kalshi NFL prop series (configs/nfl_props_series.toml)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

_DEFAULT_PATH = Path(__file__).resolve().parents[3].parent / "configs" / "nfl_props_series.toml"


@dataclass(frozen=True)
class PropSeries:
    ticker: str
    stat: str
    unit: str  # "yards" | "count"
    seasons: tuple[int, ...]


def load_series(path: Path | None = None) -> dict[str, PropSeries]:
    """Return {series_ticker: PropSeries}. Raises on a malformed file (fail closed)."""
    p = path or _DEFAULT_PATH
    with p.open("rb") as fh:
        raw = tomllib.load(fh)
    out: dict[str, PropSeries] = {}
    for row in raw.get("series", []):
        s = PropSeries(
            ticker=str(row["ticker"]).upper(),
            stat=str(row["stat"]),
            unit=str(row["unit"]),
            seasons=tuple(int(x) for x in row["seasons"]),
        )
        if s.unit not in ("yards", "count"):
            raise ValueError(f"{s.ticker}: unit must be yards|count, got {s.unit}")
        out[s.ticker] = s
    if not out:
        raise ValueError(f"no [[series]] rows in {p}")
    if len(out) != len(raw.get("series", [])):
        raise ValueError(f"duplicate series ticker in {p} — config must fail closed")
    return out


def series_for_season(series: dict[str, PropSeries], season: int) -> list[str]:
    return [t for t, s in series.items() if season in s.seasons]
