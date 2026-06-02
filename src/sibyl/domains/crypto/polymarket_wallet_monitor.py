"""Polymarket Wallet Monitor — polls Data API, detects leader trades, writes IPC.

Monitors top Polymarket wallets via the Data API, detects new positions
and exits, computes convergence, and writes structured signals to
/tmp/sibyl-dx/leader_signals.json for the OCaml copy trader strategy.

Rate limits (Polymarket Data API):
  - General: 1,000 req/10s
  - /positions: 150 req/10s
  - /trades: 200 req/10s

Tiered polling: top-N priority wallets poll every priority_poll_interval_s (5s),
remaining wallets poll every poll_interval_s (30s). Concurrent HTTP via
asyncio.gather + Semaphore to stay within rate limits.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx

from sibyl.constants import IPC_BASE_DIR

try:
    import orjson

    _HAS_ORJSON = True
except ImportError:
    import json

    _HAS_ORJSON = False

logger = logging.getLogger(__name__)


def _parse_epoch(ts: Any) -> int:
    """Convert a timestamp (int, float, ISO string, or Unix string) to integer epoch.

    Returns 0 if parsing fails — callers treat 0 as "unknown".
    """
    if isinstance(ts, (int, float)):
        v = int(ts)
        # Detect seconds vs milliseconds
        return v // 1000 if v > 2_000_000_000 else v
    if isinstance(ts, str):
        ts = ts.strip()
        if not ts:
            return 0
        # Try as integer first
        try:
            v = int(ts)
            return v // 1000 if v > 2_000_000_000 else v
        except ValueError:
            pass
        # Try ISO 8601
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return int(dt.timestamp())
        except (ValueError, AttributeError):
            return 0
    return 0


POLYMARKET_DATA_API = "https://data-api.polymarket.com"
POLYMARKET_GAMMA_API = "https://gamma-api.polymarket.com"


def _json_dumps(obj: Any) -> bytes:
    """Fast JSON serialization — orjson if available, else stdlib json."""
    if _HAS_ORJSON:
        return cast(bytes, orjson.dumps(obj))
    return json.dumps(obj).encode()


def _json_dumps_pretty(obj: Any) -> bytes:
    """Pretty JSON for IPC files (human-readable)."""
    if _HAS_ORJSON:
        return cast(bytes, orjson.dumps(obj, option=orjson.OPT_INDENT_2))
    return json.dumps(obj, indent=2).encode()


@dataclass
class WalletMonitorConfig:
    """Configuration for the wallet monitor."""

    track_top_n: int = 200
    poll_interval_s: float = 30.0
    priority_top_n: int = 50
    priority_poll_interval_s: float = 5.0
    max_concurrent_requests: int = 10
    leaderboard_refresh_m: float = 60.0
    min_trade_size_usd: float = 100.0
    track_exits: bool = True
    ipc_dir: str = IPC_BASE_DIR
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
    domain: str = "general"
    source_exchange: str = "polymarket"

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
            "domain": self.domain,
            "source_exchange": self.source_exchange,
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
    domain: str = "general"
    source_exchange: str = "polymarket"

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
            "domain": self.domain,
            "source_exchange": self.source_exchange,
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


@dataclass
class TradeEvent:
    """A single trade from the /trades endpoint."""

    trade_id: str
    wallet: str
    token_id: str
    side: str
    size: int
    price_cents: int
    timestamp: str
    market_slug: str = ""


class PolymarketWalletMonitor:
    """Polls Polymarket Data API, detects leader trades, writes to IPC.

    Supports two detection modes:
      1. Position diffing (scan_positions) — original, detects entries + exits
      2. Trade polling (scan_trades) — faster, detects exact trades with prices

    Tiered polling: top-N priority wallets poll at priority_poll_interval_s,
    remaining wallets at poll_interval_s. All HTTP requests use asyncio.gather
    bounded by a semaphore for rate limit safety.
    """

    def __init__(
        self,
        config: WalletMonitorConfig | None = None,
        client: httpx.AsyncClient | None = None,
    ):
        from sibyl.domains.shared.polymarket_domain_classifier import (
            PolymarketDomainClassifier,
        )

        self.config = config or WalletMonitorConfig()
        self._client = client
        self._owns_client = client is None
        self.leaders: dict[str, LeaderProfile] = {}
        self.known_positions: dict[str, dict[str, TrackedPosition]] = {}
        self.ipc_path = Path(self.config.ipc_dir) / "leader_signals.json"
        self._scan_cycle = 0
        self._last_leaderboard_refresh = 0.0
        self._last_bulk_scan = 0.0
        self._last_seen_trade: dict[str, int] = {}  # wallet -> last trade epoch
        # Use OrderedDict for insertion-order eviction. Previously a plain
        # set was converted to list(set)[-N/2:] for eviction — set iteration
        # order is unspecified in CPython set semantics, so dedup became
        # unreliable at the cap.
        from collections import OrderedDict as _OD

        self._seen_trade_ids: _OD[str, None] = _OD()
        self._MAX_SEEN_IDS = 50_000  # Bound to prevent memory leak in 24/7 service
        self._semaphore = asyncio.Semaphore(self.config.max_concurrent_requests)
        self._classifier = PolymarketDomainClassifier()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.config.request_timeout_s,
            )
        return self._client

    async def _get(self, url: str) -> Any:
        """GET request with error handling, bounded by semaphore."""
        async with self._semaphore:
            client = await self._get_client()
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.json()

    async def refresh_leaderboard(self) -> int:
        """Pull top N from leaderboard API across multiple time periods.

        Queries ALL, 30D, and 90D periods. Merges results: keeps best
        rank across periods to find leaders who are hot *right now* (30D),
        not just historically profitable.

        Returns number of leaders loaded.
        """
        new_leaders: dict[str, LeaderProfile] = {}

        # Note: Polymarket deprecated 30D/90D timePeriod params (~March 2026)
        for period in ("ALL",):
            rank = 1
            for offset in range(0, self.config.track_top_n, self.config.batch_size):
                limit = min(
                    self.config.batch_size,
                    self.config.track_top_n - offset,
                )
                try:
                    url = (
                        f"{POLYMARKET_DATA_API}/v1/leaderboard"
                        f"?category=OVERALL&timePeriod={period}&orderBy=PNL"
                        f"&limit={limit}&offset={offset}"
                    )
                    data = await self._get(url)
                except (httpx.HTTPError, Exception) as e:
                    logger.warning("Leaderboard fetch failed (%s offset %d): %s", period, offset, e)
                    break

                entries = data if isinstance(data, list) else data.get("data", [])
                for entry in entries:
                    wallet = entry.get(
                        "proxyWallet",
                        entry.get("userAddress", entry.get("address", "")),
                    )
                    if not wallet:
                        continue
                    pnl = float(entry.get("pnl", 0))
                    volume = float(entry.get("vol", entry.get("volume", 0)))
                    name = entry.get("userName", entry.get("username", "")) or wallet[:10]

                    existing = new_leaders.get(wallet)
                    if existing is None or rank < existing.rank:
                        # Keep best rank across periods
                        new_leaders[wallet] = LeaderProfile(
                            wallet=wallet,
                            name=name,
                            rank=rank,
                            pnl=pnl,
                            volume=volume,
                            roi=pnl / volume if volume > 0 else 0,
                            bucket=classify_bucket(pnl, volume),
                            markets_traded=int(entry.get("marketsTraded", 0)),
                        )
                    rank += 1

        if new_leaders:
            self.leaders = new_leaders
            self._last_leaderboard_refresh = time.monotonic()
            logger.info(
                "Refreshed leaderboard: %d leaders tracked (multi-period merge)",
                len(self.leaders),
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
                exits.append(
                    {
                        "token_id": token_id,
                        "prev_size": prev.size,
                        "prev_side": prev.side,
                        "prev_price_cents": prev.avg_price_cents,
                    }
                )

        # Update known positions
        new_known: dict[str, TrackedPosition] = {}
        for token_id, pos in current_by_token.items():
            size = int(float(pos.get("size", 0)))
            side = pos.get("side", "BUY")
            price = int(float(pos.get("avgPrice", 0)) * 100)
            new_known[token_id] = TrackedPosition(
                token_id=token_id,
                side=side,
                size=size,
                avg_price_cents=price,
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
        market_slug = trade.get("market_slug", trade.get("slug", ""))

        # Classify domain from market title/slug
        domain = self._classifier.classify(market_title, market_slug)

        # Estimate confidence from position size relative to volume
        confidence = min(1.0, max(0.01, profile.roi + 0.5))

        now_str = datetime.now(UTC).isoformat()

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
            domain=domain,
            source_exchange="polymarket",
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
        domain = exit_data.get("domain", "general")

        now_str = datetime.now(UTC).isoformat()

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
            domain=domain,
            source_exchange="polymarket",
        )

    def _get_priority_wallets(self) -> list[tuple[str, LeaderProfile]]:
        """Get top-N priority wallets by rank."""
        items = sorted(self.leaders.items(), key=lambda x: x[1].rank)
        return items[: self.config.priority_top_n]

    def _get_bulk_wallets(self) -> list[tuple[str, LeaderProfile]]:
        """Get non-priority wallets (rank > priority_top_n)."""
        items = sorted(self.leaders.items(), key=lambda x: x[1].rank)
        return items[self.config.priority_top_n :]

    async def _poll_wallet_positions(
        self, wallet: str, profile: LeaderProfile
    ) -> tuple[list[LeaderSignal], list[LeaderExit]]:
        """Poll a single wallet's positions and diff. Semaphore-bounded."""
        signals: list[LeaderSignal] = []
        exits: list[LeaderExit] = []
        try:
            url = f"{POLYMARKET_DATA_API}/positions?user={wallet}&limit=500"
            positions = await self._get(url)
            if not isinstance(positions, list):
                positions = positions.get("data", [])
        except (httpx.HTTPError, Exception) as e:
            logger.debug("Position fetch failed for %s: %s", wallet[:10], e)
            return signals, exits

        new_trades, exit_data = self._diff_positions(wallet, positions)

        for trade in new_trades:
            size = int(float(trade.get("size", 0)))
            price = float(trade.get("avgPrice", trade.get("price", 0)))
            usd_value = size * price
            if usd_value < self.config.min_trade_size_usd:
                continue
            signals.append(self._build_leader_signal(wallet, profile, trade))

        if self.config.track_exits:
            for ed in exit_data:
                exits.append(self._build_leader_exit(wallet, profile, ed))

        return signals, exits

    async def scan_positions(
        self,
        wallets: list[tuple[str, LeaderProfile]] | None = None,
    ) -> tuple[list[LeaderSignal], list[LeaderExit]]:
        """Poll leaders' positions concurrently, detect new trades and exits.

        If wallets is None, scans all leaders. Otherwise scans only the given subset.
        Uses asyncio.gather with semaphore-bounded HTTP for ~10x speedup.
        """
        if wallets is None:
            wallets = list(self.leaders.items())

        tasks = [self._poll_wallet_positions(w, p) for w, p in wallets]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_signals: list[LeaderSignal] = []
        all_exits: list[LeaderExit] = []
        for result in results:
            if isinstance(result, BaseException):
                logger.debug("Wallet poll failed: %s", result)
                continue
            sigs, exs = result
            all_signals.extend(sigs)
            all_exits.extend(exs)

        compute_convergence(all_signals)
        compute_exit_convergence(all_exits)
        return all_signals, all_exits

    # ── Trade-based detection (Phase 2A) ──────────────────────────────

    async def _poll_wallet_trades(
        self, wallet: str, profile: LeaderProfile
    ) -> tuple[list[LeaderSignal], list[TradeEvent]]:
        """Poll /trades for a single wallet, return new signals + raw events."""
        signals: list[LeaderSignal] = []
        events: list[TradeEvent] = []
        try:
            url = f"{POLYMARKET_DATA_API}/v1/trades?maker={wallet}&limit=10"
            data = await self._get(url)
            if not isinstance(data, list):
                data = data.get("data", data.get("trades", []))
        except (httpx.HTTPError, Exception) as e:
            logger.debug("Trades fetch failed for %s: %s", wallet[:10], e)
            return signals, events

        for trade in data:
            trade_id = str(trade.get("transactionHash", trade.get("id", trade.get("tradeId", ""))))
            if not trade_id or trade_id in self._seen_trade_ids:
                continue

            raw_ts = trade.get("timestamp", trade.get("created_at", ""))
            # Normalize ALL timestamps to integer epoch for reliable comparison
            # (avoids string comparison of mixed formats: Unix int vs ISO 8601)
            ts_epoch = _parse_epoch(raw_ts)
            last_epoch = self._last_seen_trade.get(wallet, 0)
            if last_epoch and ts_epoch and ts_epoch <= last_epoch:
                continue

            token_id = trade.get("asset", trade.get("tokenId", trade.get("asset_id", "")))
            side = trade.get("side", "BUY")
            size = int(float(trade.get("size", trade.get("amount", 0))))
            price = float(trade.get("price", 0))
            price_cents = int(price * 100) if price < 1.0 else int(price)

            usd_value = size * price
            if usd_value < self.config.min_trade_size_usd:
                continue

            self._seen_trade_ids[trade_id] = None
            event = TradeEvent(
                trade_id=trade_id,
                wallet=wallet,
                token_id=token_id,
                side=side,
                size=size,
                price_cents=max(1, min(99, price_cents)),
                timestamp=str(raw_ts),
                market_slug=trade.get("market_slug", ""),
            )
            events.append(event)

            # Build signal from trade event
            trade_dict = {
                "tokenId": token_id,
                "side": side,
                "size": str(size),
                "avgPrice": str(price),
                "title": trade.get("title", trade.get("market_slug", "")),
            }
            signals.append(self._build_leader_signal(wallet, profile, trade_dict))

        # Update last seen timestamp
        if events:
            newest = max(events, key=lambda e: _parse_epoch(e.timestamp))
            self._last_seen_trade[wallet] = _parse_epoch(newest.timestamp)

        # Evict oldest entries deterministically (FIFO via OrderedDict).
        # Keeps newest half — prevents memory growth in 24/7 service.
        while len(self._seen_trade_ids) > self._MAX_SEEN_IDS:
            self._seen_trade_ids.popitem(last=False)

        return signals, events

    async def scan_trades(
        self,
        wallets: list[tuple[str, LeaderProfile]] | None = None,
    ) -> tuple[list[LeaderSignal], list[LeaderExit]]:
        """Poll /trades endpoint for leader wallets concurrently.

        Returns (signals, exits). Exits are empty — use scan_positions
        fallback for exit detection.
        """
        if wallets is None:
            wallets = list(self.leaders.items())

        tasks = [self._poll_wallet_trades(w, p) for w, p in wallets]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_signals: list[LeaderSignal] = []
        for result in results:
            if isinstance(result, BaseException):
                logger.debug("Trade poll failed: %s", result)
                continue
            sigs, _events = result
            all_signals.extend(sigs)

        compute_convergence(all_signals)
        return all_signals, []

    def write_ipc(
        self,
        signals: list[LeaderSignal],
        exits: list[LeaderExit],
    ) -> Path:
        """Write signals to IPC file atomically.

        Uses orjson for ~5-10x faster serialization when available.
        Skips fsync on tmpfs (/tmp) since it's in-memory.
        """
        import os

        ipc_dir = Path(self.config.ipc_dir)
        ipc_dir.mkdir(parents=True, exist_ok=True)

        self._scan_cycle += 1
        leaders_active = len({s.leader_wallet for s in signals} | {e.leader_wallet for e in exits})

        payload = {
            "signals": [s.to_dict() for s in signals],
            "exits": [e.to_dict() for e in exits],
            "updated_at": datetime.now(UTC).isoformat(),
            "scan_cycle": self._scan_cycle,
            "leaders_tracked": len(self.leaders),
            "leaders_active": leaders_active,
        }

        data = _json_dumps_pretty(payload) + b"\n"

        # Atomic write: tmp + rename (skip fsync on tmpfs)
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=str(ipc_dir),
            suffix=".tmp",
            prefix="leader_signals_",
        )
        try:
            os.write(tmp_fd, data)
            # Skip fsync on tmpfs (/tmp) — it's in-memory, fsync is a no-op syscall
            if not str(ipc_dir).startswith("/tmp"):
                os.fsync(tmp_fd)
            os.close(tmp_fd)
            tmp_fd = -1
            Path(tmp_path).rename(self.ipc_path)
        except Exception:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            Path(tmp_path).unlink(missing_ok=True)
            raise

        return self.ipc_path

    async def run_once(self) -> tuple[list[LeaderSignal], list[LeaderExit]]:
        """Single scan cycle: refresh leaderboard if needed, scan, write IPC.

        Uses tiered polling:
        - Priority wallets (top-N by rank): scanned every cycle via /trades
        - Bulk wallets: scanned every bulk_interval via /positions (for exits)
        """
        now = time.monotonic()
        if (
            not self.leaders
            or now - self._last_leaderboard_refresh > self.config.leaderboard_refresh_m * 60
        ):
            await self.refresh_leaderboard()

        all_signals: list[LeaderSignal] = []
        all_exits: list[LeaderExit] = []

        # Priority wallets: fast /trades scan every cycle
        priority = self._get_priority_wallets()
        if priority:
            sigs, exits = await self.scan_trades(priority)
            all_signals.extend(sigs)
            all_exits.extend(exits)

        # Bulk wallets: /positions scan at slower interval (for exit detection)
        bulk_due = (now - self._last_bulk_scan) >= self.config.poll_interval_s
        if bulk_due:
            bulk = self._get_bulk_wallets()
            if bulk:
                sigs, exits = await self.scan_positions(bulk)
                all_signals.extend(sigs)
                all_exits.extend(exits)
            self._last_bulk_scan = now

        # Also scan priority wallets via positions periodically for exit detection
        if bulk_due and priority:
            _sigs, exits = await self.scan_positions(priority)
            all_exits.extend(exits)

        # Re-compute convergence across all signals
        if all_signals:
            compute_convergence(all_signals)
        if all_exits:
            compute_exit_convergence(all_exits)

        self.write_ipc(all_signals, all_exits)
        return all_signals, all_exits

    async def run(self) -> None:
        """Main loop: tiered polling at priority and bulk intervals.

        Priority wallets poll at priority_poll_interval_s (default 5s).
        Bulk wallets poll at poll_interval_s (default 30s).
        """
        logger.info(
            "Starting wallet monitor: %d leaders (top %d priority @ %.0fs, rest @ %.0fs)",
            self.config.track_top_n,
            self.config.priority_top_n,
            self.config.priority_poll_interval_s,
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
            await asyncio.sleep(self.config.priority_poll_interval_s)

    # ── Unix domain socket IPC (Phase 2C) ────────────────────────────

    async def start_socket_server(self) -> None:
        """Start a Unix domain socket server for push-based IPC.

        Pushes newline-delimited JSON signals to connected OCaml clients
        immediately on detection, eliminating file-polling latency.
        """
        import os

        self._socket_path = Path(self.config.ipc_dir) / "copy_signals.sock"
        # Clean up stale socket
        if self._socket_path.exists():
            os.unlink(str(self._socket_path))

        self._socket_clients: list[asyncio.StreamWriter] = []
        self._socket_server = await asyncio.start_unix_server(
            self._handle_socket_client,
            path=str(self._socket_path),
        )
        logger.info("Socket server listening at %s", self._socket_path)

    async def _handle_socket_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle a new socket client connection."""
        self._socket_clients.append(writer)
        logger.info("Socket client connected (total: %d)", len(self._socket_clients))
        try:
            # Keep connection alive until client disconnects
            while True:
                data = await reader.read(1024)
                if not data:
                    break
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self._socket_clients.remove(writer)
            writer.close()
            logger.info("Socket client disconnected (remaining: %d)", len(self._socket_clients))

    async def push_signals_to_socket(self, signals: list[LeaderSignal]) -> int:
        """Push signals to all connected socket clients.

        Returns number of clients that received the data.
        """
        if not hasattr(self, "_socket_clients") or not self._socket_clients:
            return 0

        payload = {
            "signals": [s.to_dict() for s in signals],
            "updated_at": datetime.now(UTC).isoformat(),
            "scan_cycle": self._scan_cycle,
        }
        line = _json_dumps(payload) + b"\n"

        sent = 0
        dead_clients: list[asyncio.StreamWriter] = []
        for writer in self._socket_clients:
            try:
                writer.write(line)
                await writer.drain()
                sent += 1
            except (ConnectionResetError, BrokenPipeError, OSError):
                dead_clients.append(writer)

        for dead in dead_clients:
            self._socket_clients.remove(dead)
            try:
                dead.close()
            except Exception:
                pass

        return sent

    async def stop_socket_server(self) -> None:
        """Stop the socket server and close all clients."""
        if hasattr(self, "_socket_server") and self._socket_server:
            self._socket_server.close()
            await self._socket_server.wait_closed()
        if hasattr(self, "_socket_clients"):
            for writer in self._socket_clients:
                try:
                    writer.close()
                except Exception:
                    pass
            self._socket_clients.clear()
        if hasattr(self, "_socket_path") and self._socket_path.exists():
            import os

            os.unlink(str(self._socket_path))

    async def close(self) -> None:
        """Close HTTP client and socket server if we own them."""
        await self.stop_socket_server()
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
