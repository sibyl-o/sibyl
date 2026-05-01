"""Crypto MEV / DEX flow fetcher — Pillar 5 (alpha-discovery push).

Per the 2026-04-30 audit, MEV (maximum extractable value) and DEX
(decentralized exchange) flow are the highest-leverage free crypto
ingestion gap. Liquidation cascades are usually preceded by MEV
sandwich-attack volume spikes; large DEX-to-CEX migrations precede
order-book depth collapse on the centralized side.

Two free-tier sources:

* **Flashbots MEV-Inspect (Eden Network mirror)** — open-source,
  publishes daily MEV breakdowns by type (sandwich, arbitrage,
  liquidation) for Ethereum mainnet.
* **The Graph (Uniswap v3 subgraph)** — free public subgraph for
  large-pool swap volumes, pool TVL, swap-vs-liquidity ratios.

The fetcher abstracts both behind one API and falls back per-source
when one is rate-limited; if both are down, returns an empty
DataFrame (the caller treats this as "no data, run again tomorrow"
matching the BLS / AIS / USPTO contract from Pillar 4).

Per the audit's anti-recommendation, we deliberately stay on
free-tier endpoints — Eigenphi Pro ($800/mo) and Glassnode Pro
($30/mo) would unlock another 30+ features but the free-source
ceiling is far from saturated.

Designed for the daily ``sibyl-ingest-crypto-mev`` systemd timer
(see ``deploy/systemd/sibyl-ingest-crypto-mev.{service,timer}``).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pandas as pd

logger = logging.getLogger(__name__)


MEV_INSPECT_BASE = "https://data.flashbots.net/mev-inspect"
THE_GRAPH_UNISWAP_V3 = "https://api.thegraph.com/subgraphs/name/uniswap/uniswap-v3"


# Default top Uniswap v3 pools by TVL — the ones whose flow actually
# moves the macro picture. Pool ids are checksum-normalised mainnet
# addresses; the subgraph accepts lower-case so the fetcher caller
# converts.
DEFAULT_POOLS: tuple[tuple[str, str], ...] = (
    ("USDC-WETH-0.05%", "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640"),
    ("WBTC-WETH-0.30%", "0xcbcdf9626bc03e24f779434178a73a0b4bad62ed"),
    ("USDC-WETH-0.30%", "0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8"),
    ("DAI-WETH-0.30%", "0xc2e9f25be6257c210d7adf0d4cd6e3e881ba25f8"),
    ("USDC-USDT-0.01%", "0x3416cf6c708da44db2624d63ea0aaef7113527c6"),
)


class MEVDexFetcher:
    """Async fetcher for free-tier MEV + DEX flow signals.

    Args:
        timeout: HTTP request timeout in seconds. Default 30.
        lookback_days: Window for MEV daily aggregates. Default 7.
    """

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        lookback_days: int = 7,
    ) -> None:
        self._client = httpx.AsyncClient(timeout=timeout)
        self._lookback_days = lookback_days

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        *,
        pools: tuple[tuple[str, str], ...] | None = None,
    ) -> pd.DataFrame:
        """Fetch MEV + DEX flow aggregates.

        Returns long-format DataFrame:
        ``date, source, metric, value``.

        Empty on total upstream failure — same soft-fail contract as
        the Pillar 4 fetchers.
        """
        rows: list[dict[str, Any]] = []
        now = datetime.now(UTC)

        # MEV daily breakdown (Flashbots).
        mev_metrics = await self._fetch_mev_daily()
        for metric_name, value in (mev_metrics or {}).items():
            if value is None:
                continue
            rows.append(
                {
                    "date": now,
                    "source": "flashbots_mev_inspect",
                    "metric": metric_name,
                    "value": float(value),
                }
            )

        # DEX pool flow (The Graph / Uniswap v3).
        targets = pools or DEFAULT_POOLS
        for pool_label, pool_id in targets:
            metrics = await self._fetch_pool_flow(pool_id)
            if metrics is None:
                logger.info("MEV/DEX: no data for pool %s", pool_label)
                continue
            for metric_name, value in metrics.items():
                if value is None:
                    continue
                rows.append(
                    {
                        "date": now,
                        "source": f"uniswap_v3:{pool_label}",
                        "metric": metric_name,
                        "value": float(value),
                    }
                )

        if not rows:
            return pd.DataFrame(columns=["date", "source", "metric", "value"])
        df = pd.DataFrame(rows)
        df["date"] = pd.to_datetime(df["date"], utc=True)
        return df.sort_values(["source", "metric"]).reset_index(drop=True)

    # ------------------------------------------------------------------
    # MEV — Flashbots
    # ------------------------------------------------------------------

    async def _fetch_mev_daily(self) -> dict[str, Any] | None:
        """Fetch daily MEV totals by type (sandwich/arb/liquidation).

        Flashbots publishes daily aggregates as a public CSV-ish JSON
        endpoint. Returns dict on success, None on any upstream failure.
        """
        end = datetime.now(UTC)
        start = end - timedelta(days=self._lookback_days)
        params = {
            "start": start.strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
        }
        try:
            resp = await self._client.get(
                f"{MEV_INSPECT_BASE}/daily-summary",
                params=params,
            )
        except httpx.HTTPError as exc:
            logger.info("MEV-Inspect HTTP error: %s", exc)
            return None
        if resp.status_code != 200:
            logger.info("MEV-Inspect returned %d", resp.status_code)
            return None
        try:
            data = resp.json()
        except ValueError:
            logger.info("MEV-Inspect returned non-JSON body")
            return None
        return _parse_mev_daily(data)

    # ------------------------------------------------------------------
    # DEX flow — The Graph
    # ------------------------------------------------------------------

    async def _fetch_pool_flow(self, pool_id: str) -> dict[str, Any] | None:
        """Query Uniswap v3 subgraph for one pool's flow stats."""
        # The Graph GraphQL POST. Bounded fields keep the response small.
        query = """
        query Pool($id: String!) {
          pool(id: $id) {
            id
            volumeUSD
            totalValueLockedUSD
            txCount
            poolDayData(first: 1, orderBy: date, orderDirection: desc) {
              volumeUSD
              tvlUSD
            }
          }
        }
        """
        try:
            resp = await self._client.post(
                THE_GRAPH_UNISWAP_V3,
                json={"query": query, "variables": {"id": pool_id.lower()}},
            )
        except httpx.HTTPError as exc:
            logger.info("Uniswap subgraph HTTP error: %s", exc)
            return None
        if resp.status_code != 200:
            logger.info("Uniswap subgraph returned %d", resp.status_code)
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return _parse_pool_response(data)


# ---------------------------------------------------------------------------
# Pure parsers (testable without HTTP)
# ---------------------------------------------------------------------------


def _parse_mev_daily(data: Any) -> dict[str, Any] | None:
    """Pull (sandwich, arbitrage, liquidation) USD totals from MEV-Inspect.

    Tolerates two response shapes: a list of {date,type,usd} rows, or a
    single rolled-up dict.
    """
    if isinstance(data, dict) and "totals" in data:
        totals = data["totals"]
        return {
            "mev_sandwich_usd": _as_float(totals.get("sandwich")),
            "mev_arbitrage_usd": _as_float(totals.get("arbitrage")),
            "mev_liquidation_usd": _as_float(totals.get("liquidation")),
            "mev_total_usd": _as_float(totals.get("total")),
        }
    if isinstance(data, list):
        out = {
            "mev_sandwich_usd": 0.0,
            "mev_arbitrage_usd": 0.0,
            "mev_liquidation_usd": 0.0,
            "mev_total_usd": 0.0,
        }
        for row in data:
            kind = str(row.get("type", "")).lower()
            usd = _as_float(row.get("usd")) or 0.0
            key = f"mev_{kind}_usd"
            if key in out:
                out[key] += usd
            out["mev_total_usd"] += usd
        return out
    return None


def _parse_pool_response(data: dict[str, Any]) -> dict[str, Any] | None:
    """Pull volume/tvl/txCount + 24h slice from The Graph response.

    Returns None when the subgraph reports query errors or the pool
    record is missing.
    """
    if "errors" in data:
        return None
    pool = data.get("data", {}).get("pool") if isinstance(data, dict) else None
    if not pool:
        return None
    pool_day = pool.get("poolDayData") or []
    today_vol = pool_day[0].get("volumeUSD") if pool_day else None
    today_tvl = pool_day[0].get("tvlUSD") if pool_day else None
    return {
        "dex_pool_volume_usd_total": _as_float(pool.get("volumeUSD")),
        "dex_pool_tvl_usd": _as_float(pool.get("totalValueLockedUSD")),
        "dex_pool_tx_count_total": _as_float(pool.get("txCount")),
        "dex_pool_volume_usd_24h": _as_float(today_vol),
        "dex_pool_tvl_usd_24h": _as_float(today_tvl),
    }


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
