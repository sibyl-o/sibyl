#!/usr/bin/env python3
"""One arm, one session, one process — the ADR-023 Phase-4 producer, rebuilt.

Replaces the `sibyl-strat@` template design, which was one systemd instance per
arm and was never started even once: 9 of 11 arms had no process for 40 days
while the measurement timers ran happily against them.

Deliberately ONE arm per invocation. The plan's step 4 adds arms as modules
inside this process, not as new systemd instances — a fleet of dormant
instances is exactly what produced the phantom evidence, and a single process
that either trades or records why it did not is auditable in a way a fleet of
`active` units is not.

EXIT CODES (the project's vocabulary):
  0  the session was GREEN — a fill, or a coded decline
  2  the session ran and was NOT green (detected: rejected, timed out, crashed)
  1  the runner itself is broken (bad config, no credentials, unusable clock)
  64 argparse usage error

2 is deliberately distinct from 1. A producer that ran and could not trade is a
measurement worth having; a producer that could not run is an outage. Collapsing
them is how "the service is active" came to mean nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from collections.abc import Sequence  # noqa: E402

from sibyl.exchanges.alpaca.auth import AlpacaAuth  # noqa: E402
from sibyl.exchanges.alpaca.client import AlpacaClient, OptionLeg  # noqa: E402
from sibyl.markets.base import ContractNotFoundError, Order, Side  # noqa: E402
from sibyl.trading.sleeves.broker_seam import SleeveBroker  # noqa: E402
from sibyl.trading.sleeves.reconciler import reconcile_sessions  # noqa: E402
from sibyl.trading.sleeves.rules.put_credit_spread import (  # noqa: E402
    NoUsableQuote,
    PutCreditSpreadRule,
)
from sibyl.trading.sleeves.session_runner import run_session  # noqa: E402

logger = logging.getLogger("sleeve_producer")

DEFAULT_SESSIONS_DIR = Path("data/sleeves")
DEFAULT_TRADE_LOG = Path("data/options_trades.jsonl")


class AlpacaMarket:
    """Adapts the Alpaca client to the rule's market port.

    Thin on purpose: the rule is the part with judgement in it and is unit
    tested against a fake, so this layer only reshapes. Anything it cannot READ
    raises ``NoUsableQuote``, which the runner records as the coded decline
    ``quote_unavailable`` rather than as a strategy decision.

    That guarantee is IMPLEMENTED, not just stated, and NARROWLY (P2b panel,
    7 of 7 legs): only ``ContractNotFoundError`` — the vendor ANSWERING that
    the data does not exist — becomes ``NoUsableQuote``. Every other
    ``MarketError`` (401 auth, 422 a request WE built wrong, 429, 5xx) still
    propagates into a streak-breaking ``failed``: a malformed OCC symbol that
    404s/422s forever must break the streak loudly, not decline green daily
    while the campaign looks healthy. This also gives ``ContractNotFoundError``
    ONE meaning system-wide: "the vendor answered: absent" (matching its role
    in the tri-state submit recovery). A TypeError in our own code likewise
    stays loud — the coded decline must never become a rug for defects.
    """

    def __init__(self, client: AlpacaClient) -> None:
        self.client = client

    async def spot_cents(self, underlying: str) -> int:
        try:
            md = await self.client.get_market_data(underlying)
        except ContractNotFoundError as exc:
            logger.warning("spot 404 for %s — verify symbol encoding: %s", underlying, exc)
            raise NoUsableQuote(f"no market data for {underlying}: {exc}") from exc
        if md.last_price_cents is None:
            # A valid response with no last trade is a no-quote condition
            # (illiquid/pre-open), not a defect — int(None) would have crashed
            # into a streak-breaking failed (panel, GLM).
            raise NoUsableQuote(f"no last price for {underlying}")
        return int(md.last_price_cents)

    async def put_chain(self, underlying: str, *, dte_min: int, dte_max: int) -> list[dict]:
        from datetime import timedelta

        today = datetime.now(UTC).date()
        try:
            contracts = await self.client.get_options_chain(
                underlying,
                expiration_date_gte=(today + timedelta(days=dte_min)).isoformat(),
                expiration_date_lte=(today + timedelta(days=dte_max)).isoformat(),
                option_type="put",
                limit=500,
            )
        except ContractNotFoundError as exc:
            logger.warning("chain 404 for %s — verify symbol encoding: %s", underlying, exc)
            raise NoUsableQuote(f"no chain for {underlying}: {exc}") from exc
        if not contracts:
            raise NoUsableQuote(f"empty put chain for {underlying}")
        # NEAREST expiry only. Mixing expiries would let the rule build a
        # calendar spread while believing it built a vertical.
        by_exp: dict[str, list] = {}
        for c in contracts:
            by_exp.setdefault(str(c.expiration_date), []).append(c)
        nearest = sorted(by_exp)[0]
        return [
            {
                "symbol": str(c.symbol),
                "strike_price": float(c.strike_price),
                "expiration_date": nearest,
            }
            for c in by_exp[nearest]
        ]

    async def quotes(self, symbols: list[str]) -> dict[str, Any]:
        try:
            snap: dict[str, Any] = await self.client.get_options_snapshot(list(symbols))
            return snap
        except ContractNotFoundError as exc:
            logger.warning("snapshot 404 (%d symbols) — verify encoding: %s", len(symbols), exc)
            raise NoUsableQuote(f"no snapshot for {len(symbols)} symbols: {exc}") from exc


class _BrokerAdapter:
    """Gives the runner the raw nested order it needs for PER-LEG fill prices.

    The submit response carries no per-leg prices; they only appear on a nested
    re-fetch, and the sleeve ledger cannot book a spread without them.
    """

    def __init__(self, client: AlpacaClient) -> None:
        self.client = client

    async def place_multileg_options_order(
        self,
        *,
        legs: Sequence[OptionLeg],
        qty: int,
        net_price_cents: int,
        side: Side,
        order_id: str = "",
    ) -> Order:
        # Explicitly mirrors the SleeveBroker seam (P5 panel HIGH): the prior
        # `**kw: Any -> Any` satisfied any typed anchor VACUOUSLY — Any
        # swallowed the exact legs/side parameters the leg-conversion bug
        # rode in on — and let a typo'd kwarg flow to the client at runtime.
        return await self.client.place_multileg_options_order(
            legs=legs,
            qty=qty,
            net_price_cents=net_price_cents,
            side=side,
            order_id=order_id,
        )

    async def get_order_raw(self, order_id: str) -> dict:
        data: dict = await self.client._request(
            "GET", f"/v2/orders/{order_id}", params={"nested": "true"}
        )
        return data

    async def get_order_by_client_id(self, client_order_id: str) -> dict:
        """Recovery path. Alpaca rejects a re-used client_order_id, so a
        filled-but-unpolled order would otherwise be orphaned: not green, no
        trade-log entry, and a live position the sleeve NAV omits."""
        data: dict = await self.client._request(
            "GET",
            "/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id, "nested": "true"},
        )
        return data


def _adapter_conforms(adapter: _BrokerAdapter) -> SleeveBroker:
    """mypy's structural check of the REAL adapter against the seam — the
    anchor lives HERE, in the module mypy actually sees, because a typed
    assignment in the test file checks nothing (the test imports this module
    dynamically, so the symbol is Any to mypy there). P5 panel, 5 legs."""
    return adapter


# Which of THIS vendor's exceptions mean "the broker answered: no such order".
# `run_session` needs it to tell a confirmed absence (`failed`) from an
# unreachable broker (`unknown`), and only this layer knows the answer. Alpaca's
# 404 handler raises ContractNotFoundError, which is NOT a LookupError — so
# run_session's stdlib default matches nothing here and this wiring is load-
# bearing, not decorative. Round-tripped against a real 404 in
# tests/unit/scripts/test_producer_not_found_wiring.py rather than asserted.
NOT_FOUND_EXCEPTIONS: tuple[type[BaseException], ...] = (ContractNotFoundError,)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--arm", default="spy_put_credit_spread", help="the ONE arm to run")
    p.add_argument("--underlying", default="SPY")
    p.add_argument("--sleeve-base-cents", type=int, default=1_000_000)
    p.add_argument("--sessions-dir", type=Path, default=DEFAULT_SESSIONS_DIR)
    p.add_argument("--trade-log", type=Path, default=DEFAULT_TRADE_LOG)
    p.add_argument("--max-polls", type=int, default=30)
    p.add_argument("--poll-interval-s", type=float, default=2.0)
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="evaluate the rule and print the plan; place NO order and record NO session",
    )
    return p.parse_args(argv)


async def _main(args: argparse.Namespace) -> int:
    client = AlpacaClient(AlpacaAuth.from_env())
    try:
        rule = PutCreditSpreadRule(market=AlpacaMarket(client), underlying=args.underlying)

        if args.dry_run:
            # Deliberately does NOT record a session: a dry run is not an
            # observation, and writing one would inflate the streak that gates
            # registration.
            plan = await rule(
                arm=args.arm,
                now=datetime.now(UTC),
                sleeve_base_cents=args.sleeve_base_cents,
            )
            print(f"DRY RUN plan: {plan}")
            return 0 if plan is not None else 42

        # P3: resolve what prior sessions could not know, BEFORE the gates —
        # a filled-but-unknown order becomes the verified fill; a died order
        # becomes an honest failed; the risk budget reads the truth. Fail-soft:
        # if the reconciler itself cannot run, the unknowns STAND, which is the
        # conservative state (budget stays held).
        try:
            resolved = await reconcile_sessions(
                _BrokerAdapter(client),
                arm=args.arm,
                sessions_path=args.sessions_dir / f"sessions_{args.arm}.jsonl",
                trade_log_path=args.trade_log,
                today=datetime.now(UTC).date(),
                not_found_exceptions=NOT_FOUND_EXCEPTIONS,
            )
            for r in resolved:
                print(f"reconciled: {r.explain}")
        except Exception:  # noqa: BLE001 — unknowns standing is the safe state
            logger.warning("reconciler failed — unresolved rows stand", exc_info=True)

        outcome = await run_session(
            arm=args.arm,
            rule=rule,
            broker=_BrokerAdapter(client),
            now=datetime.now(UTC),
            sessions_path=args.sessions_dir / f"sessions_{args.arm}.jsonl",
            trade_log_path=args.trade_log,
            sleeve_base_cents=args.sleeve_base_cents,
            max_polls=args.max_polls,
            poll_interval_s=args.poll_interval_s,
            no_quote_exceptions=(NoUsableQuote,),
            not_found_exceptions=NOT_FOUND_EXCEPTIONS,
        )
        print(outcome.explain)
        return 0 if outcome.green else 42
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _parse_args(argv)
    try:
        return asyncio.run(_main(args))
    except Exception:
        # Exit 1 = the RUNNER is broken (credentials, clock, config), which is
        # an outage. A session that ran and failed to trade exits 2 from
        # `_main` and never reaches here.
        logger.exception("producer could not run")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
