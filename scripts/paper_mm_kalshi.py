#!/usr/bin/env python3
"""Market-making paper trader for Kalshi prediction markets.

Wires the MarketMaker strategy to live Kalshi prices, using domain models
(economics or crypto) to generate fair values. Tracks two-sided P&L
in a checkpoint JSON compatible with compare_paper.py.

The MM posts bid/ask quotes around model fair value, profiting from
spread capture when both sides fill. Inventory risk is managed via
quote skewing.

Usage:
    uv run python scripts/paper_mm_kalshi.py --domain economics
    uv run python scripts/paper_mm_kalshi.py --domain crypto --once
    uv run python scripts/paper_mm_kalshi.py --domain economics --spread 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("paper_mm_kalshi")


#: Set on the first failed notification, so a broken notifier is ONE error, not one per cycle.
_SD_NOTIFY_FAILED = False


def _sd_notify(state: str) -> None:
    """Best-effort systemd notification, never fatal.

    Outside systemd (no ``NOTIFY_SOCKET``) there is nothing to notify, and it returns.
    Under systemd it notifies with ``debug=True``: ``sdnotify``'s default swallows every
    connect and send failure, so a socket that is gone would starve the watchdog in
    silence. Such a failure (or the package missing) is logged ONCE at ERROR, since under
    WatchdogSec it means systemd kills this book every period; later pings are still
    attempted, so a transient failure does not become permanent silence."""
    global _SD_NOTIFY_FAILED
    if not os.environ.get("NOTIFY_SOCKET"):
        return
    try:
        import sdnotify

        sdnotify.SystemdNotifier(debug=True).notify(state)
    except Exception:  # noqa: BLE001 - a notification must never stop the book
        if not _SD_NOTIFY_FAILED:
            _SD_NOTIFY_FAILED = True
            logger.error(
                "sd_notify(%r) failed: under WatchdogSec, systemd will restart this book "
                "every period",
                state,
                exc_info=True,
            )


#: Failed cycles in a row after which the loop stops pinging its watchdog, so systemd
#: restarts the book (a fresh client and model) rather than a loop that fails fast forever
#: reporting itself alive. One successful cycle resets the count.
MAX_FAILED_CYCLES_BEFORE_RESTART = 30

# Kalshi fee model
KALSHI_TAKER_RATE = 0.07


def kalshi_fee_cents(price_cents: float) -> float:
    """Round-trip Kalshi taker fee in cents."""
    p = price_cents / 100.0
    return 2.0 * KALSHI_TAKER_RATE * p * (1.0 - p) * 100.0


# ---------------------------------------------------------------------------
# Contract discovery
# ---------------------------------------------------------------------------

# Economics contracts (manually specified, matching paper_economics.toml)
ECONOMICS_CONTRACTS = [
    "KXFEDDECISION-26MAR-H0",
    "KXFEDDECISION-26MAR-C1",
    "KXFEDDECISION-26MAY-H0",
    "KXFEDDECISION-26MAY-C1",
    "KXFEDDECISION-26JUN-C1",
    "KXFEDCOMBO-26MAR-0-T0",
    "KXCPI-26MAR-T3.3",
    "KXCPI-26APR-T3.1",
    "KXCPI-26MAY-T3.0",
    "KXGDP-26Q1-T2.0",
    "KXGDP-26Q2-T1.5",
    "KXPAYROLLS-26MAR-T150",
    "KXPAYROLLS-26APR-T200",
]

# Crypto series to scan
CRYPTO_SERIES = ["KXBTC", "KXETH"]


# ---------------------------------------------------------------------------
# Paper MM Trader
# ---------------------------------------------------------------------------


class PaperMMTrader:
    """Market-making paper trader wiring MarketMaker to Kalshi."""

    def __init__(
        self,
        domain: str,
        model_dir: str = "",
        base_spread: int = 2,
        quote_size: int = 10,
        max_inventory: int = 50,
        poll_interval: int = 60,
        checkpoint_path: str = "",
        bankroll_cents: int = 500_000,
        contract_ids: list[str] | None = None,
    ) -> None:
        self._domain = domain
        self._model_dir = model_dir
        self._base_spread = base_spread
        self._quote_size = quote_size
        self._max_inventory = max_inventory
        self._poll_interval = poll_interval
        self._bankroll_cents = bankroll_cents
        self._contract_ids = contract_ids
        self._running = True

        if not checkpoint_path:
            checkpoint_path = f"data/paper_mm_{domain}_state.json"
        self._checkpoint_path = Path(checkpoint_path)

        # Lazy init
        self._client: Any = None
        self._parser: Any = None
        self._model: Any = None
        self._mm: Any = None

        self._state = self._load_state()

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum: int, frame: object) -> None:
        logger.info("Received signal %d, shutting down", signum)
        self._running = False

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    def _load_state(self) -> dict:
        if self._checkpoint_path.exists():
            try:
                state = json.loads(self._checkpoint_path.read_text())
                logger.info(
                    "Loaded MM checkpoint: %d quotes, %d fills",
                    state.get("quotes_generated", 0),
                    state.get("total_fills", 0),
                )
                # Boot reconcile vs the append-only ledger (shared residual-
                # book protection, 2026-07-12). Gated + fail-soft inside the
                # helper; ledger domain matches the shadow producer's
                # ``mm_<domain>``.
                try:
                    from sibyl.learning.paper_ledger import reconcile_realized_checkpoint

                    state["realized_pnl_cents"] = reconcile_realized_checkpoint(
                        f"mm_{self._domain}", int(state.get("realized_pnl_cents") or 0)
                    )
                except Exception:  # noqa: BLE001 — reconcile must never block boot
                    logger.debug("mm boot reconcile skipped", exc_info=True)
                return state
            except Exception:
                pass
        return {
            "initial_equity_cents": self._bankroll_cents,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "trade_count": 0,
            "winning_trades": 0,
            "positions": {},
            "pnl_history": [],
            "kill_switch": {"active": False},
            "drawdown": {"max_drawdown_pct": 0.0},
            "start_time": datetime.now(UTC).isoformat(),
            "domain": self._domain,
            "quotes_generated": 0,
            "total_fills": 0,
            "bid_fills": 0,
            "ask_fills": 0,
            "spread_captured_cents": 0,
            "quote_log": [],
            "fill_log": [],
            "last_scan_time": None,
            "scan_count": 0,
        }

    def _save_state(self) -> None:
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self._checkpoint_path.write_text(json.dumps(self._state, indent=2) + "\n")

    # ------------------------------------------------------------------
    # Component init
    # ------------------------------------------------------------------

    async def _init_components(self) -> None:
        """Initialize Kalshi client, parser, model, and MarketMaker."""
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient
        from sibyl.trading.market_maker import MarketMaker, MarketMakerConfig

        auth = KalshiAuth.from_env()
        self._client = KalshiClient(auth=auth)
        logger.info("Kalshi client initialized")

        # MarketMaker strategy
        mm_config = MarketMakerConfig(
            base_spread_cents=self._base_spread,
            quote_size=self._quote_size,
            max_inventory=self._max_inventory,
            cooldown_seconds=max(10, self._poll_interval // 2),
        )
        self._mm = MarketMaker(config=mm_config)

        # Domain-specific model + parser
        if self._domain == "economics":
            await self._init_economics()
        elif self._domain == "crypto":
            await self._init_crypto()
        else:
            raise ValueError(f"Unsupported domain: {self._domain}")

    async def _init_economics(self) -> None:
        from sibyl.domains.economics.model import EconomicsPredictionModel
        from sibyl.domains.economics.parser import EconomicsContractParser
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        self._parser = EconomicsContractParser()
        model_dir = self._model_dir or "models/economics_bayesian_v3"
        self._model = EconomicsPredictionModel(model_dir=model_dir)

        # Load macro data for features
        self._macro_provider = MacroDataProvider(data_dir="data/crypto")
        self._macro_provider.load()
        logger.info("Economics model + macro data loaded")

        if not self._contract_ids:
            self._contract_ids = ECONOMICS_CONTRACTS

    async def _init_crypto(self) -> None:
        from sibyl.domains.crypto.model import CryptoPredictionModel
        from sibyl.domains.crypto.parser import CryptoContractParser

        self._parser = CryptoContractParser()
        model_dir = self._model_dir or "models/crypto_v11"
        self._model = CryptoPredictionModel(model_dir=model_dir)

        if not self._contract_ids:
            # Discover from Kalshi
            self._contract_ids = await self._discover_crypto_contracts()

    async def _discover_crypto_contracts(self) -> list[str]:
        """Scan Kalshi for active crypto contracts."""
        from sibyl.domains.crypto.market_scanner import CryptoMarketScanner

        scanner = CryptoMarketScanner(self._client)
        try:
            summary = await scanner.scan()
            tickers = [m.ticker for m in summary.markets if m.parsed]
            logger.info("Discovered %d crypto contracts on Kalshi", len(tickers))
            return tickers
        except Exception as e:
            logger.error("Crypto discovery failed: %s", e)
            return []

    # ------------------------------------------------------------------
    # Market data fetching
    # ------------------------------------------------------------------

    async def _fetch_market(self, contract_id: str) -> Any | None:
        """Fetch current market data for a contract from Kalshi.

        Returns a MarketData object (not dict).
        """
        try:
            return await self._client.get_market_data(contract_id)
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Fair value computation
    # ------------------------------------------------------------------

    def _compute_fair_value(self, contract_id: str) -> tuple[float, float] | None:
        """Compute model fair value in cents + confidence for a contract.

        Returns (fair_value_cents, confidence) or None.
        """
        if not self._parser.can_handle(contract_id):
            return None

        parsed = self._parser.parse(contract_id)
        if parsed is None:
            return None

        try:
            if self._domain == "economics":
                return self._economics_fair_value(contract_id, parsed)
            elif self._domain == "crypto":
                return self._crypto_fair_value(contract_id, parsed)
        except Exception as e:
            logger.debug("Fair value failed for %s: %s", contract_id, e)
        return None

    def _economics_fair_value(
        self, contract_id: str, parsed: Any,
    ) -> tuple[float, float] | None:
        """Get economics model fair value."""
        # Build feature context from macro data
        context: dict[str, Any] = {}
        if self._macro_provider is not None:
            try:
                context = self._macro_provider.get_features()
            except Exception:
                pass

        result = self._model.predict_full(contract_id, parsed, **context)
        prob = result.get("probability", 0.5)
        confidence = result.get("confidence", 0.5)
        return (prob * 100, confidence)

    def _crypto_fair_value(
        self, contract_id: str, parsed: Any,
    ) -> tuple[float, float] | None:
        """Get crypto model fair value."""
        result = self._model.predict_full(contract_id, parsed)
        prob = result.get("probability", 0.5)
        confidence = result.get("confidence", 0.5)
        return (prob * 100, confidence)

    # ------------------------------------------------------------------
    # Simulated fill logic
    # ------------------------------------------------------------------

    def _simulate_fills(
        self,
        contract_id: str,
        bid: int | None,
        ask: int | None,
        market_mid: int,
        spread: int,
    ) -> list[dict]:
        """Simulate fills based on market prices vs our quotes.

        Simple model: if our bid >= market ask, we get filled on bid.
        If our ask <= market bid, we get filled on ask.
        With probability proportional to quote competitiveness.
        """
        fills = []
        mkt_bid = max(1, market_mid - spread // 2)
        mkt_ask = min(99, market_mid + spread // 2)

        # Bid fill: our bid >= market ask (we're crossing)
        # Or with probability if our bid is close to market ask
        if bid is not None and bid >= mkt_ask:
            fills.append({
                "side": "yes",
                "price": bid,
                "qty": self._quote_size,
                "type": "bid_fill",
            })
        elif bid is not None and bid >= mkt_ask - 1:
            # Near-touch fill with 30% probability
            import random
            if random.random() < 0.30:
                fills.append({
                    "side": "yes",
                    "price": bid,
                    "qty": self._quote_size,
                    "type": "bid_fill",
                })

        # Ask fill: our ask <= market bid
        if ask is not None and ask <= mkt_bid:
            fills.append({
                "side": "no",
                "price": 100 - ask,  # NO price
                "qty": self._quote_size,
                "type": "ask_fill",
            })
        elif ask is not None and ask <= mkt_bid + 1:
            import random
            if random.random() < 0.30:
                fills.append({
                    "side": "no",
                    "price": 100 - ask,
                    "qty": self._quote_size,
                    "type": "ask_fill",
                })

        return fills

    async def _process_fills(self, contract_id: str, fills: list[dict]) -> None:
        """Update state from simulated fills."""
        for fill in fills:
            # Update MM inventory
            await self._mm.on_fill(
                contract_id, fill["side"], fill["price"], fill["qty"],
            )

            # Update positions
            pos = self._state["positions"].setdefault(contract_id, {
                "net_yes": 0,
                "avg_entry_cents": 0,
                "cost_cents": 0,
            })

            if fill["side"] == "yes":
                old_qty = pos["net_yes"]
                new_qty = old_qty + fill["qty"]
                cost = fill["price"] * fill["qty"]
                pos["cost_cents"] += cost
                pos["net_yes"] = new_qty
                if new_qty > 0:
                    pos["avg_entry_cents"] = pos["cost_cents"] / new_qty
                self._state["bid_fills"] = self._state.get("bid_fills", 0) + 1
            else:
                old_qty = pos["net_yes"]
                new_qty = old_qty - fill["qty"]
                revenue = fill["price"] * fill["qty"]

                # If reducing position, realize P&L
                if old_qty > 0:
                    entry_cost = pos["avg_entry_cents"] * min(fill["qty"], old_qty)
                    pnl = revenue - entry_cost
                    self._state["realized_pnl_cents"] += round(pnl)
                    if pnl > 0:
                        self._state["winning_trades"] += 1
                    self._shadow_ledger_realized(
                        contract_id,
                        fill["side"],
                        int(min(fill["qty"], old_qty)),
                        int(fill["price"]),
                        round(pnl),
                    )

                pos["net_yes"] = new_qty
                if new_qty <= 0:
                    pos["cost_cents"] = 0
                self._state["ask_fills"] = self._state.get("ask_fills", 0) + 1

            self._state["total_fills"] = self._state.get("total_fills", 0) + 1
            self._state["trade_count"] += 1

    def _shadow_ledger_realized(
        self, contract_id: str, side: str, quantity: int, price_cents: int, realized_pnl_cents: int
    ) -> None:
        """Append a realized-P&L ``adjustment`` to the shadow paper-ledger (ADR-013).

        The MM book is a residual book (persists only ``realized_pnl_cents``), so
        each position-reducing fill books an ``adjustment`` with the per-close
        realized delta. The ledger domain is ``mm_<domain>`` (e.g. ``mm_economics``)
        to match the soak's filename-derived domain for ``paper_mm_<domain>_state
        .json``. Gated behind ``SIBYL_PAPER_LEDGER_SHADOW=1``, fail-soft.
        """
        if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
            return
        try:
            from sibyl.learning.paper_ledger import LedgerEvent, append_event, idempotency_key

            occurred = datetime.now(UTC)
            append_event(
                LedgerEvent(
                    domain=f"mm_{self._domain}",
                    event_type="adjustment",
                    contract_id=contract_id,
                    side=side,
                    quantity=int(quantity),
                    price_cents=int(price_cents),
                    realized_pnl_cents=int(realized_pnl_cents),
                    occurred_at=occurred,
                    idempotency_key=idempotency_key("adjustment", contract_id, occurred),
                )
            )
        except Exception:  # noqa: BLE001 — shadow path must never break the MM loop
            logger.debug("mm shadow-ledger append failed", exc_info=True)

            # Log fill
            fill_log = self._state.setdefault("fill_log", [])
            fill_log.append({
                "ts": datetime.now(UTC).isoformat(),
                "contract": contract_id,
                **fill,
            })
            if len(fill_log) > 1000:
                self._state["fill_log"] = fill_log[-1000:]

    # ------------------------------------------------------------------
    # Evaluation cycle
    # ------------------------------------------------------------------

    async def evaluate(self) -> dict:
        """Single MM evaluation cycle."""
        if self._client is None:
            await self._init_components()

        contracts = self._contract_ids or []
        quotes_this_cycle = 0
        fills_this_cycle = 0
        active_contracts = 0

        for contract_id in contracts:
            # Fetch live market data (returns MarketData or None)
            market_data = await self._fetch_market(contract_id)
            if market_data is None:
                continue

            mid = round(market_data.mid_cents)
            if mid <= 0:
                continue

            active_contracts += 1
            mkt_spread = max(1, market_data.yes_ask_cents - market_data.yes_bid_cents)

            # Compute model fair value
            fv = self._compute_fair_value(contract_id)
            if fv is None:
                continue

            fv_cents, confidence = fv
            self._mm.set_fair_value(contract_id, fv_cents, confidence)

            # Get MM quotes
            signals = await self._mm.on_market_data(contract_id, market_data)

            if signals:
                quotes_this_cycle += 1
                self._state["quotes_generated"] = self._state.get("quotes_generated", 0) + 1

                # Extract bid/ask from signals
                bid_price = None
                ask_price = None
                for sig in signals:
                    if sig.side.value == "yes":
                        bid_price = sig.price_cents
                    else:
                        ask_price = 100 - sig.price_cents  # Convert NO price to YES ask

                # Log quote
                quote_entry = {
                    "ts": datetime.now(UTC).isoformat(),
                    "contract": contract_id,
                    "fair_value": round(fv_cents, 1),
                    "confidence": round(confidence, 2),
                    "market_mid": mid,
                    "bid": bid_price,
                    "ask": ask_price,
                    "spread": (ask_price - bid_price) if bid_price and ask_price else None,
                    "inventory": self._mm.get_inventory(contract_id),
                }
                quote_log = self._state.setdefault("quote_log", [])
                quote_log.append(quote_entry)
                if len(quote_log) > 1000:
                    self._state["quote_log"] = quote_log[-1000:]

                # Simulate fills
                fills = self._simulate_fills(
                    contract_id, bid_price, ask_price, mid, mkt_spread,
                )
                if fills:
                    await self._process_fills(contract_id, fills)
                    fills_this_cycle += len(fills)

        # Update equity history
        equity = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state.get("unrealized_pnl_cents", 0)
        )
        history = self._state.setdefault("pnl_history", [])
        history.append({
            "ts": datetime.now(UTC).isoformat(),
            "equity_cents": equity,
        })
        if len(history) > 10000:
            self._state["pnl_history"] = history[-10000:]

        self._state["last_scan_time"] = datetime.now(UTC).isoformat()
        self._state["scan_count"] = self._state.get("scan_count", 0) + 1
        self._save_state()

        return {
            "active_contracts": active_contracts,
            "quotes": quotes_this_cycle,
            "fills": fills_this_cycle,
        }

    # ------------------------------------------------------------------
    # Display
    # ------------------------------------------------------------------

    def display_status(self, cycle_result: dict) -> None:
        """Rich console output for current cycle."""
        try:
            from rich.console import Console
            from rich.table import Table
            console = Console()
        except ImportError:
            return

        equity_cents = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state.get("unrealized_pnl_cents", 0)
        )
        pnl_cents = equity_cents - self._state["initial_equity_cents"]
        pnl_pct = pnl_cents / self._state["initial_equity_cents"] * 100

        console.print(
            f"\n[bold]MM Paper Trader ({self._domain})[/] — "
            f"{datetime.now(UTC):%H:%M:%S UTC}"
        )
        console.print(
            f"  Equity: ${equity_cents / 100:.2f}  "
            f"P&L: {pnl_cents / 100:+.2f} ({pnl_pct:+.2f}%)  "
            f"Quotes: {self._state.get('quotes_generated', 0)}  "
            f"Fills: {self._state.get('total_fills', 0)}  "
            f"Scan #{self._state.get('scan_count', 0)}"
        )
        console.print(
            f"  This cycle: {cycle_result['active_contracts']} active, "
            f"{cycle_result['quotes']} quoted, {cycle_result['fills']} filled"
        )

        # Recent quotes table
        recent_quotes = self._state.get("quote_log", [])[-10:]
        if recent_quotes:
            table = Table(title="Recent Quotes")
            table.add_column("Contract", style="bold", max_width=28)
            table.add_column("FV", justify="right")
            table.add_column("Mid", justify="right")
            table.add_column("Bid", justify="right")
            table.add_column("Ask", justify="right")
            table.add_column("Spread", justify="right")
            table.add_column("Inv", justify="right")
            table.add_column("Conf", justify="right")

            for q in recent_quotes:
                spread = q.get("spread")
                table.add_row(
                    q["contract"][:28],
                    f"{q['fair_value']:.0f}¢",
                    f"{q['market_mid']}¢",
                    f"{q['bid']}¢" if q.get("bid") else "-",
                    f"{q['ask']}¢" if q.get("ask") else "-",
                    f"{spread}¢" if spread else "-",
                    str(q.get("inventory", 0)),
                    f"{q['confidence']:.2f}",
                )
            console.print(table)

        # MM stats
        mm_stats = self._mm.stats if self._mm else {}
        if mm_stats:
            console.print(
                f"  MM stats: {mm_stats.get('bid_signals', 0)} bids, "
                f"{mm_stats.get('ask_signals', 0)} asks, "
                f"spread captured: {mm_stats.get('spread_captured_cents', 0)}¢"
            )

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def run(self, *, once: bool = False) -> None:
        """Main polling loop."""
        logger.info(
            "MM Paper Trader starting (domain=%s, spread=%d, poll=%ds)",
            self._domain, self._base_spread, self._poll_interval,
        )

        loop = asyncio.new_event_loop()
        failed_in_a_row = 0
        try:
            while self._running:
                try:
                    result = loop.run_until_complete(self.evaluate())
                    self.display_status(result)
                    failed_in_a_row = 0
                except Exception:
                    failed_in_a_row += 1
                    logger.exception("Evaluation cycle failed")
                # The unit's WatchdogSec needs this: without it systemd killed the book every
                # 2h (#1886). A failed cycle is a live loop and pings; a hung one goes quiet,
                # and so does one that has failed MAX_FAILED_CYCLES_BEFORE_RESTART in a row.
                if failed_in_a_row < MAX_FAILED_CYCLES_BEFORE_RESTART:
                    _sd_notify("WATCHDOG=1")
                elif failed_in_a_row == MAX_FAILED_CYCLES_BEFORE_RESTART:
                    logger.error(
                        "%d evaluation cycles failed in a row: no longer pinging the watchdog, "
                        "so systemd restarts this book", failed_in_a_row,
                    )

                if once:
                    break

                time.sleep(self._poll_interval)
        finally:
            loop.close()

        logger.info("MM Paper Trader stopped")
        self._save_state()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(description="Market-making paper trader for Kalshi")
    ap.add_argument("--domain", default="economics",
                    choices=["economics", "crypto"],
                    help="Domain for fair value model (default: economics)")
    ap.add_argument("--model-dir", default="",
                    help="Model directory override")
    ap.add_argument("--spread", type=int, default=2,
                    help="Base spread in cents (default: 2)")
    ap.add_argument("--quote-size", type=int, default=10,
                    help="Contracts per quote (default: 10)")
    ap.add_argument("--max-inventory", type=int, default=50,
                    help="Max net inventory per contract (default: 50)")
    ap.add_argument("--poll-interval", type=int, default=60,
                    help="Poll interval in seconds (default: 60)")
    ap.add_argument("--once", action="store_true",
                    help="Run single evaluation and exit")
    ap.add_argument("--contracts", default=None,
                    help="Comma-separated contract IDs (overrides discovery)")
    args = ap.parse_args()

    contracts = args.contracts.split(",") if args.contracts else None

    trader = PaperMMTrader(
        domain=args.domain,
        model_dir=args.model_dir,
        base_spread=args.spread,
        quote_size=args.quote_size,
        max_inventory=args.max_inventory,
        poll_interval=args.poll_interval,
        contract_ids=contracts,
    )
    trader.run(once=args.once)


if __name__ == "__main__":
    main()
