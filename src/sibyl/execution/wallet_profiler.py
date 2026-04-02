"""Historical wallet profiler for Polymarket copy trading.

Fetches trade history for leader wallets via the Polymarket Data API,
computes performance metrics (win rate, holding period, trade frequency,
domain concentration, streak analysis, edge consistency), and persists
profiles to parquet for use by the copy trade executor and leader scorer.

Supports incremental profiling: only fetches trades newer than the last
profiled timestamp for each wallet.

Rate limits: ~20 req/s via asyncio.sleep pacing between paginated fetches.
Concurrency: bounded by max_concurrent_wallets semaphore (default 5).
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

POLYMARKET_DATA_API = "https://data-api.polymarket.com"


def _max_consecutive(outcomes: list[int], target: int) -> int:
    """Count the longest consecutive run of *target* in *outcomes*."""
    max_run = 0
    current = 0
    for o in outcomes:
        if o == target:
            current += 1
            max_run = max(max_run, current)
        else:
            current = 0
    return max_run


@dataclass
class WalletProfileConfig:
    """Configuration for the wallet profiler."""

    max_trades_per_wallet: int = 5000
    page_size: int = 500
    max_concurrent_wallets: int = 5
    data_path: Path = field(default_factory=lambda: Path("data/wallet_profiles.parquet"))
    incremental: bool = True


@dataclass
class WalletProfile:
    """Computed profile metrics for a single wallet."""

    wallet: str
    total_trades: int
    win_rate: float  # fraction of profitable trades (PnL > 0)
    avg_holding_period_hours: float  # mean time between entry and exit for matched pairs
    trade_frequency_per_day: float  # trades / calendar days in active period
    avg_trade_size_usd: float
    domain_concentration: float  # Herfindahl index of market slug distribution
    top_domains: list[str]  # top 3 market categories by trade count
    max_consecutive_wins: int
    max_consecutive_losses: int
    edge_consistency: float  # std of rolling 20-trade win rate windows
    first_trade_ts: str  # ISO timestamp
    last_trade_ts: str  # ISO timestamp
    profiled_at: str  # ISO timestamp


class WalletProfiler:
    """Profile Polymarket wallets from historical trade data.

    Fetches paginated trade history from the Data API, pairs buys with
    sells per token to compute PnL, and derives quality metrics stored
    as WalletProfile dataclasses.  Profiles are persisted to parquet
    and support incremental updates.
    """

    def __init__(
        self,
        config: WalletProfileConfig | None = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        self.config = config or WalletProfileConfig()
        self._client = httpx.AsyncClient(timeout=timeout)
        self._semaphore = asyncio.Semaphore(self.config.max_concurrent_wallets)
        self._last_profiled: dict[str, str] = {}  # wallet -> last trade timestamp

        # Load existing profiles for incremental support
        if self.config.incremental and self.config.data_path.exists():
            existing = self.load()
            self._last_profiled = {w: p.last_trade_ts for w, p in existing.items()}

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    # ── Data fetching ────────────────────────────────────────────────

    async def _fetch_wallet_trades(self, wallet: str) -> list[dict]:
        """Paginated fetch of trade history for a wallet.

        Uses ``/v1/trades?maker={wallet}&limit={page_size}``.
        Paginates via cursor: after the first page, adds
        ``&before={oldest_timestamp}``.  Stops when an empty page is
        returned, max_trades is reached, or the last-profiled timestamp
        is hit (incremental mode).

        Rate limited at ~20 req/s (50 ms sleep between requests).
        """
        trades: list[dict] = []
        cursor: str | None = None
        max_pages = self.config.max_trades_per_wallet // self.config.page_size + 1

        for _ in range(max_pages):
            params: dict[str, str | int] = {
                "maker": wallet,
                "limit": self.config.page_size,
            }
            if cursor:
                params["before"] = cursor

            try:
                resp = await self._client.get(
                    f"{POLYMARKET_DATA_API}/v1/trades",
                    params=params,
                )
                resp.raise_for_status()
                page = resp.json()
            except Exception as e:
                logger.warning("Trade fetch failed for %s: %s", wallet[:10], e)
                break

            if not isinstance(page, list) or not page:
                break

            # Check incremental cutoff
            last_profiled = self._last_profiled.get(wallet)
            for trade in page:
                ts = str(trade.get("timestamp", trade.get("created_at", "")))
                if last_profiled and ts <= last_profiled:
                    # Reached previously profiled trades
                    return trades
                trades.append(trade)

            if len(trades) >= self.config.max_trades_per_wallet:
                break

            # Cursor: oldest timestamp in this page
            oldest = page[-1]
            cursor = str(oldest.get("timestamp", oldest.get("created_at", "")))

            await asyncio.sleep(0.05)  # rate limit ~20 req/s

        return trades[: self.config.max_trades_per_wallet]

    # ── Profile computation ──────────────────────────────────────────

    def _compute_profile(self, wallet: str, trades: list[dict]) -> WalletProfile | None:
        """Compute profile metrics from raw trade records.

        Returns None if *trades* is empty.
        """
        if not trades:
            return None

        # Parse trades into structured records
        records: list[dict] = []
        for t in trades:
            ts = t.get("timestamp", t.get("created_at", ""))
            if isinstance(ts, (int, float)):
                ts_str = datetime.fromtimestamp(ts, tz=UTC).isoformat()
            else:
                ts_str = str(ts)

            token_id = t.get("asset", t.get("tokenId", t.get("asset_id", "")))
            side = t.get("side", "BUY")
            size = float(t.get("size", t.get("amount", 0)))
            price = float(t.get("price", 0))
            usd_value = size * price
            market_slug = t.get("market_slug", t.get("title", "unknown"))

            records.append(
                {
                    "timestamp": ts_str,
                    "token_id": token_id,
                    "side": side,
                    "size": size,
                    "price": price,
                    "usd_value": usd_value,
                    "market_slug": market_slug,
                }
            )

        # Sort chronologically
        records.sort(key=lambda r: r["timestamp"])

        total_trades = len(records)
        avg_trade_size = sum(r["usd_value"] for r in records) / total_trades if total_trades else 0

        # ── Win rate: pair buys and sells per token_id ───────────
        token_trades: dict[str, list[dict]] = defaultdict(list)
        for r in records:
            token_trades[r["token_id"]].append(r)

        wins, losses = 0, 0
        holding_periods: list[float] = []

        for _token_id, token_recs in token_trades.items():
            buys = [r for r in token_recs if r["side"] == "BUY"]
            sells = [r for r in token_recs if r["side"] == "SELL"]
            # Simple FIFO pairing: match each sell with the earliest unmatched buy
            buy_queue = list(buys)
            for sell in sells:
                if not buy_queue:
                    break
                buy = buy_queue.pop(0)
                pnl = (sell["price"] - buy["price"]) * min(buy["size"], sell["size"])
                if pnl > 0:
                    wins += 1
                else:
                    losses += 1
                # Holding period
                try:
                    buy_dt = datetime.fromisoformat(buy["timestamp"].replace("Z", "+00:00"))
                    sell_dt = datetime.fromisoformat(sell["timestamp"].replace("Z", "+00:00"))
                    hours = (sell_dt - buy_dt).total_seconds() / 3600
                    if hours >= 0:
                        holding_periods.append(hours)
                except (ValueError, TypeError):
                    pass

        completed = wins + losses
        win_rate = wins / completed if completed > 0 else 0.0
        avg_holding = sum(holding_periods) / len(holding_periods) if holding_periods else 0.0

        # ── Trade frequency ──────────────────────────────────────
        first_ts = records[0]["timestamp"]
        last_ts = records[-1]["timestamp"]
        try:
            first_dt = datetime.fromisoformat(first_ts.replace("Z", "+00:00"))
            last_dt = datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
            days_active = max(1.0, (last_dt - first_dt).total_seconds() / 86400)
            freq = total_trades / days_active
        except (ValueError, TypeError):
            freq = 0.0

        # ── Domain concentration (Herfindahl index on market slugs) ──
        slug_counts: dict[str, int] = defaultdict(int)
        for r in records:
            slug_counts[r["market_slug"]] += 1
        total = sum(slug_counts.values())
        hhi = sum((c / total) ** 2 for c in slug_counts.values()) if total > 0 else 0.0
        top_domains = sorted(slug_counts, key=lambda k: slug_counts[k], reverse=True)[:3]

        # ── Max consecutive wins/losses ──────────────────────────
        outcomes: list[int] = []
        for _token_id, token_recs in token_trades.items():
            buys = [r for r in token_recs if r["side"] == "BUY"]
            sells = [r for r in token_recs if r["side"] == "SELL"]
            buy_q = list(buys)
            for sell in sells:
                if not buy_q:
                    break
                buy = buy_q.pop(0)
                pnl = (sell["price"] - buy["price"]) * min(buy["size"], sell["size"])
                outcomes.append(1 if pnl > 0 else 0)

        max_consec_wins = _max_consecutive(outcomes, 1)
        max_consec_losses = _max_consecutive(outcomes, 0)

        # ── Edge consistency: std of rolling 20-trade win rate windows ──
        edge_std = 0.0
        if len(outcomes) >= 20:
            window_rates = []
            for i in range(len(outcomes) - 19):
                window = outcomes[i : i + 20]
                window_rates.append(sum(window) / 20)
            edge_std = float(np.std(window_rates, ddof=1)) if len(window_rates) > 1 else 0.0

        now = datetime.now(UTC).isoformat()
        return WalletProfile(
            wallet=wallet,
            total_trades=total_trades,
            win_rate=win_rate,
            avg_holding_period_hours=avg_holding,
            trade_frequency_per_day=freq,
            avg_trade_size_usd=avg_trade_size,
            domain_concentration=hhi,
            top_domains=top_domains,
            max_consecutive_wins=max_consec_wins,
            max_consecutive_losses=max_consec_losses,
            edge_consistency=edge_std,
            first_trade_ts=first_ts,
            last_trade_ts=last_ts,
            profiled_at=now,
        )

    # ── Public API ───────────────────────────────────────────────────

    async def profile_wallet(self, wallet: str) -> WalletProfile | None:
        """Fetch trades and compute profile for a single wallet."""
        async with self._semaphore:
            trades = await self._fetch_wallet_trades(wallet)
            return self._compute_profile(wallet, trades)

    async def profile_all(self, wallets: list[str]) -> dict[str, WalletProfile]:
        """Profile multiple wallets concurrently (semaphore-bounded)."""
        tasks = [self.profile_wallet(w) for w in wallets]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        profiles: dict[str, WalletProfile] = {}
        for wallet, result in zip(wallets, results):
            if isinstance(result, WalletProfile):
                profiles[wallet] = result
            elif isinstance(result, Exception):
                logger.warning("Profile failed for %s: %s", wallet[:10], result)
        return profiles

    # ── Persistence ──────────────────────────────────────────────────

    def save(self, profiles: dict[str, WalletProfile]) -> None:
        """Persist wallet profiles to parquet."""
        rows: list[dict] = []
        for p in profiles.values():
            rows.append(
                {
                    "wallet": p.wallet,
                    "total_trades": p.total_trades,
                    "win_rate": p.win_rate,
                    "avg_holding_period_hours": p.avg_holding_period_hours,
                    "trade_frequency_per_day": p.trade_frequency_per_day,
                    "avg_trade_size_usd": p.avg_trade_size_usd,
                    "domain_concentration": p.domain_concentration,
                    "top_domains": ",".join(p.top_domains),
                    "max_consecutive_wins": p.max_consecutive_wins,
                    "max_consecutive_losses": p.max_consecutive_losses,
                    "edge_consistency": p.edge_consistency,
                    "first_trade_ts": p.first_trade_ts,
                    "last_trade_ts": p.last_trade_ts,
                    "profiled_at": p.profiled_at,
                }
            )
        if rows:
            df = pd.DataFrame(rows)
            self.config.data_path.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(self.config.data_path, index=False)
            logger.info("Saved %d wallet profiles to %s", len(rows), self.config.data_path)

    def load(self) -> dict[str, WalletProfile]:
        """Load wallet profiles from parquet."""
        if not self.config.data_path.exists():
            return {}
        df = pd.read_parquet(self.config.data_path)
        profiles: dict[str, WalletProfile] = {}
        for _, row in df.iterrows():
            top_d = row.get("top_domains", "")
            profiles[row["wallet"]] = WalletProfile(
                wallet=row["wallet"],
                total_trades=int(row["total_trades"]),
                win_rate=float(row["win_rate"]),
                avg_holding_period_hours=float(row["avg_holding_period_hours"]),
                trade_frequency_per_day=float(row["trade_frequency_per_day"]),
                avg_trade_size_usd=float(row["avg_trade_size_usd"]),
                domain_concentration=float(row["domain_concentration"]),
                top_domains=top_d.split(",") if isinstance(top_d, str) and top_d else [],
                max_consecutive_wins=int(row["max_consecutive_wins"]),
                max_consecutive_losses=int(row["max_consecutive_losses"]),
                edge_consistency=float(row["edge_consistency"]),
                first_trade_ts=str(row["first_trade_ts"]),
                last_trade_ts=str(row["last_trade_ts"]),
                profiled_at=str(row["profiled_at"]),
            )
        return profiles
