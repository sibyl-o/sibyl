"""Polymarket Wallet Monitor — polls Data API, detects leader trades, writes IPC.

Monitors top Polymarket wallets via the Data API, detects new positions
and exits, computes convergence, and writes structured signals to
/tmp/sibyl-dx/leader_signals.json for the OCaml copy trader strategy.

Rate limits (Polymarket Data API):
  - General: 1,000 req/10s
  - /positions: 150 req/10s
  - /trades: 200 req/10s

With 200 leaders polled every 30s ≈ 6.7 req/s — well within limits.
"""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

POLYMARKET_DATA_API = "https://data-api.polymarket.com"
POLYMARKET_GAMMA_API = "https://gamma-api.polymarket.com"


@dataclass
class WalletMonitorConfig:
    """Configuration for the wallet monitor."""

    track_top_n: int = 200
    poll_interval_s: float = 30.0
    leaderboard_refresh_m: float = 60.0
    min_trade_size_usd: float = 100.0
    track_exits: bool = True
    ipc_dir: str = "/tmp/sibyl-dx"
    request_timeout_s: float = 10.0
    batch_size: int = 50


@dataclass
class LeaderProfile:
    """Tracked leader wallet profile."""

    wallet: str
    name: str
    rank: int
    pnl: float
    volume: float
    roi: float
    bucket: str
    markets_traded: int = 0


@dataclass
class TrackedPosition:
    """A position we're tracking for change detection."""

    token_id: str
    side: str
    size: int
    avg_price_cents: int


@dataclass
class LeaderSignal:
    """A detected leader trade signal."""

    leader_wallet: str
    leader_name: str
    leader_rank: int
    leader_roi: float
    leader_bucket: str
    token_id: str
    market_title: str
    side: str
    leader_price_cents: int
    leader_size: int
    current_yes_bid: int
    current_yes_ask: int
    leader_confidence: float
    convergence_count: int
    time_to_resolution_hours: float
    detected_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "leader_wallet": self.leader_wallet,
            "leader_name": self.leader_name,
            "leader_rank": self.leader_rank,
            "leader_roi": self.leader_roi,
            "leader_bucket": self.leader_bucket,
            "token_id": self.token_id,
            "market_title": self.market_title,
            "side": self.side,
            "leader_price_cents": self.leader_price_cents,
            "leader_size": self.leader_size,
            "current_yes_bid": self.current_yes_bid,
            "current_yes_ask": self.current_yes_ask,
            "leader_confidence": self.leader_confidence,
            "convergence_count": self.convergence_count,
            "time_to_resolution_hours": self.time_to_resolution_hours,
            "detected_at": self.detected_at,
        }


@dataclass
class LeaderExit:
    """A detected leader position exit."""

    leader_wallet: str
    leader_name: str
    token_id: str
    market_title: str
    exit_side: str
    exit_price_cents: int
    exit_size: int
    convergence_exit_count: int
    detected_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "leader_wallet": self.leader_wallet,
            "leader_name": self.leader_name,
            "token_id": self.token_id,
            "market_title": self.market_title,
            "exit_side": self.exit_side,
            "exit_price_cents": self.exit_price_cents,
            "exit_size": self.exit_size,
            "convergence_exit_count": self.convergence_exit_count,
            "detected_at": self.detected_at,
        }


def classify_bucket(pnl: float, volume: float) -> str:
    """Classify trader into strategy bucket by ROI.

    Based on analysis of top 500 Polymarket wallets:
    - conviction (>25% ROI): concentrated bets in niche markets
    - specialist (10-25% ROI): domain experts with moderate volume
    - active_trader (3-10% ROI): frequent, moderate-edge traders
    - grinder (1-3% ROI): high-frequency active traders
    - market_maker (<1% ROI): automated spread capture
    """
    if volume <= 0:
        return "market_maker"
    roi = pnl / volume
    if roi > 0.25:
        return "conviction"
    if roi > 0.10:
        return "specialist"
    if roi > 0.03:
        return "active_trader"
    if roi > 0.01:
        return "grinder"
    return "market_maker"


def compute_convergence(
    signals: list[LeaderSignal],
) -> None:
    """Count how many leaders are on the same side of each market.

    Mutates convergence_count on each signal in-place.
    """
    market_sides: dict[str, dict[str, int]] = {}
    for s in signals:
        if s.token_id not in market_sides:
            market_sides[s.token_id] = {"BUY": 0, "SELL": 0}
        market_sides[s.token_id][s.side] += 1

    for s in signals:
        counts = market_sides.get(s.token_id)
        if counts:
            s.convergence_count = counts.get(s.side, 0)


def compute_exit_convergence(exits: list[LeaderExit]) -> None:
    """Count how many leaders exited the same market.

    Mutates convergence_exit_count on each exit in-place.
    """
    market_exits: dict[str, int] = {}
    for ex in exits:
        market_exits[ex.token_id] = market_exits.get(ex.token_id, 0) + 1

    for ex in exits:
        ex.convergence_exit_count = market_exits.get(ex.token_id, 0)


class PolymarketWalletMonitor:
    """Polls Polymarket Data API, detects leader trades, writes to IPC."""

    def __init__(
        self,
        config: WalletMonitorConfig | None = None,
        client: httpx.AsyncClient | None = None,
    ):
        self.config = config or WalletMonitorConfig()
        self._client = client
        self._owns_client = client is None
        self.leaders: dict[str, LeaderProfile] = {}
        self.known_positions: dict[str, dict[str, TrackedPosition]] = {}
        self.ipc_path = Path(self.config.ipc_dir) / "leader_signals.json"
        self._scan_cycle = 0
        self._last_leaderboard_refresh = 0.0

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.config.request_timeout_s,
            )
        return self._client

    async def _get(self, url: str) -> Any:
        """GET request with error handling."""
        client = await self._get_client()
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.json()

    async def refresh_leaderboard(self) -> int:
        """Pull top N from leaderboard API, classify into buckets.

        Returns number of leaders loaded.
        """
        new_leaders: dict[str, LeaderProfile] = {}
        rank = 1

        for offset in range(0, self.config.track_top_n, self.config.batch_size):
            limit = min(
                self.config.batch_size,
                self.config.track_top_n - offset,
            )
            try:
                url = (
                    f"{POLYMARKET_DATA_API}/v1/leaderboard"
                    f"?category=OVERALL&timePeriod=ALL&orderBy=PNL"
                    f"&limit={limit}&offset={offset}"
                )
                data = await self._get(url)
            except (httpx.HTTPError, Exception) as e:
                logger.warning("Leaderboard fetch failed at offset %d: %s", offset, e)
                break

            entries = data if isinstance(data, list) else data.get("data", [])
            for entry in entries:
                wallet = entry.get("userAddress", entry.get("address", ""))
                if not wallet:
                    continue
                pnl = float(entry.get("pnl", 0))
                volume = float(entry.get("volume", 0))
                name = entry.get("username") or wallet[:10]
                profile = LeaderProfile(
                    wallet=wallet,
                    name=name,
                    rank=rank,
                    pnl=pnl,
                    volume=volume,
                    roi=pnl / volume if volume > 0 else 0,
                    bucket=classify_bucket(pnl, volume),
                    markets_traded=int(entry.get("marketsTraded", 0)),
                )
                new_leaders[wallet] = profile
                rank += 1

        if new_leaders:
            self.leaders = new_leaders
            self._last_leaderboard_refresh = time.monotonic()
            logger.info(
                "Refreshed leaderboard: %d leaders tracked", len(self.leaders)
            )

        return len(self.leaders)

    def _diff_positions(
        self,
        wallet: str,
        current_positions: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Compare current positions to known, return (new_trades, exits).

        new_trades: positions that are new or increased in size
        exits: positions that disappeared or decreased
        """
        known = self.known_positions.get(wallet, {})
        new_trades: list[dict[str, Any]] = []
        exits: list[dict[str, Any]] = []

        current_by_token: dict[str, dict[str, Any]] = {}
        for pos in current_positions:
            token_id = pos.get("tokenId", pos.get("token_id", ""))
            if not token_id:
                continue
            size = int(float(pos.get("size", 0)))
            if size <= 0:
                continue
            current_by_token[token_id] = pos

            prev = known.get(token_id)
            if prev is None:
                # New position
                new_trades.append(pos)
            elif size > prev.size:
                # Increased position
                new_trades.append(pos)

        # Check for exits (positions that disappeared)
        for token_id, prev in known.items():
            if token_id not in current_by_token:
                exits.append({
                    "token_id": token_id,
                    "prev_size": prev.size,
                    "prev_side": prev.side,
                    "prev_price_cents": prev.avg_price_cents,
                })

        # Update known positions
        new_known: dict[str, TrackedPosition] = {}
        for token_id, pos in current_by_token.items():
            size = int(float(pos.get("size", 0)))
            side = pos.get("side", "BUY")
            price = int(float(pos.get("avgPrice", 0)) * 100)
            new_known[token_id] = TrackedPosition(
                token_id=token_id, side=side, size=size, avg_price_cents=price,
            )
        self.known_positions[wallet] = new_known

        return new_trades, exits

    def _build_leader_signal(
        self,
        wallet: str,
        profile: LeaderProfile,
        trade: dict[str, Any],
    ) -> LeaderSignal:
        """Build a LeaderSignal from a detected position change."""
        token_id = trade.get("tokenId", trade.get("token_id", ""))
        side = trade.get("side", "BUY")
        size = int(float(trade.get("size", 0)))
        price_cents = int(float(trade.get("avgPrice", trade.get("price", 0))) * 100)
        market_title = trade.get("title", trade.get("market_title", ""))

        # Estimate confidence from position size relative to volume
        confidence = min(1.0, max(0.01, profile.roi + 0.5))

        now_str = datetime.now(timezone.utc).isoformat()

        return LeaderSignal(
            leader_wallet=wallet,
            leader_name=profile.name,
            leader_rank=profile.rank,
            leader_roi=profile.roi,
            leader_bucket=profile.bucket,
            token_id=token_id,
            market_title=market_title,
            side=side,
            leader_price_cents=max(1, min(99, price_cents)),
            leader_size=size,
            current_yes_bid=max(1, price_cents - 1),
            current_yes_ask=min(99, price_cents + 1),
            leader_confidence=confidence,
            convergence_count=0,
            time_to_resolution_hours=-1.0,
            detected_at=now_str,
        )

    def _build_leader_exit(
        self,
        wallet: str,
        profile: LeaderProfile,
        exit_data: dict[str, Any],
    ) -> LeaderExit:
        """Build a LeaderExit from a detected position closure."""
        token_id = exit_data.get("token_id", "")
        prev_side = exit_data.get("prev_side", "BUY")
        exit_side = "SELL" if prev_side == "BUY" else "BUY"
        prev_price = exit_data.get("prev_price_cents", 50)
        prev_size = exit_data.get("prev_size", 0)

        now_str = datetime.now(timezone.utc).isoformat()

        return LeaderExit(
            leader_wallet=wallet,
            leader_name=profile.name,
            token_id=token_id,
            market_title="",
            exit_side=exit_side,
            exit_price_cents=max(1, min(99, prev_price)),
            exit_size=prev_size,
            convergence_exit_count=0,
            detected_at=now_str,
        )

    async def scan_positions(self) -> tuple[list[LeaderSignal], list[LeaderExit]]:
        """Poll each leader's current positions, detect new trades and exits.

        Returns (new_signals, exit_signals).
        """
        all_signals: list[LeaderSignal] = []
        all_exits: list[LeaderExit] = []

        for wallet, profile in self.leaders.items():
            try:
                url = (
                    f"{POLYMARKET_DATA_API}/positions"
                    f"?user={wallet}&limit=500"
                )
                positions = await self._get(url)
                if not isinstance(positions, list):
                    positions = positions.get("data", [])
            except (httpx.HTTPError, Exception) as e:
                logger.debug("Position fetch failed for %s: %s", wallet[:10], e)
                continue

            new_trades, exits = self._diff_positions(wallet, positions)

            # Filter by minimum trade size
            for trade in new_trades:
                size = int(float(trade.get("size", 0)))
                price = float(trade.get("avgPrice", trade.get("price", 0)))
                usd_value = size * price
                if usd_value < self.config.min_trade_size_usd:
                    continue
                signal = self._build_leader_signal(wallet, profile, trade)
                all_signals.append(signal)

            if self.config.track_exits:
                for exit_data in exits:
                    exit_signal = self._build_leader_exit(wallet, profile, exit_data)
                    all_exits.append(exit_signal)

        # Compute convergence
        compute_convergence(all_signals)
        compute_exit_convergence(all_exits)

        return all_signals, all_exits

    def write_ipc(
        self,
        signals: list[LeaderSignal],
        exits: list[LeaderExit],
    ) -> Path:
        """Write signals to IPC file atomically."""
        ipc_dir = Path(self.config.ipc_dir)
        ipc_dir.mkdir(parents=True, exist_ok=True)

        self._scan_cycle += 1
        leaders_active = len({
            s.leader_wallet for s in signals
        } | {
            e.leader_wallet for e in exits
        })

        payload = {
            "signals": [s.to_dict() for s in signals],
            "exits": [e.to_dict() for e in exits],
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "scan_cycle": self._scan_cycle,
            "leaders_tracked": len(self.leaders),
            "leaders_active": leaders_active,
        }

        # Atomic write: tmp + rename
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=str(ipc_dir), suffix=".tmp", prefix="leader_signals_",
        )
        try:
            with open(tmp_fd, "w") as f:
                json.dump(payload, f, indent=2)
                f.write("\n")
            Path(tmp_path).rename(self.ipc_path)
        except Exception:
            Path(tmp_path).unlink(missing_ok=True)
            raise

        return self.ipc_path

    async def run_once(self) -> tuple[list[LeaderSignal], list[LeaderExit]]:
        """Single scan cycle: refresh leaderboard if needed, scan, write IPC."""
        now = time.monotonic()
        if (
            not self.leaders
            or now - self._last_leaderboard_refresh
            > self.config.leaderboard_refresh_m * 60
        ):
            await self.refresh_leaderboard()

        signals, exits = await self.scan_positions()
        self.write_ipc(signals, exits)
        return signals, exits

    async def run(self) -> None:
        """Main loop: poll positions at configured interval."""
        logger.info(
            "Starting wallet monitor: tracking top %d, poll every %.0fs",
            self.config.track_top_n,
            self.config.poll_interval_s,
        )
        while True:
            try:
                signals, exits = await self.run_once()
                if signals or exits:
                    logger.info(
                        "Cycle %d: %d signals, %d exits",
                        self._scan_cycle,
                        len(signals),
                        len(exits),
                    )
            except Exception:
                logger.exception("Monitor cycle failed")
            await asyncio.sleep(self.config.poll_interval_s)

    async def close(self) -> None:
        """Close HTTP client if we own it."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
