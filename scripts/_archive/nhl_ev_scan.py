"""One-off: rank current Kalshi NHL futures contracts by model EV.

Scope: futures only (Stanley Cup / Conference / Division). Game-level
moneylines are skipped because the local Mac DB only has games through
2024-25 — the feature extractor needs current-season prior games to
produce meaningful per-game predictions, and we don't have those locally.
NucBox has fresh data; futures Elo here uses all historical games which
is stale-but-coherent.

Read-only. No orders. No Kalshi auth required (uses public market endpoint).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import httpx

from sibyl.domains.nhl.db import NHLDatabase
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.domains.nhl.parser import NHLContractParser

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("nhl_ev_scan")
logger.setLevel(logging.INFO)

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"


@dataclass
class Scored:
    ticker: str
    title: str
    contract_type: str
    yes_bid: int
    yes_ask: int
    volume: int
    open_interest: float
    p_model: float
    p_market: float
    edge_cents: float
    ev_per_dollar: float
    team: str


async def _fetch_open_markets(series: str) -> list[dict]:
    out: list[dict] = []
    cursor: str | None = None
    async with httpx.AsyncClient(timeout=30.0) as client:
        while True:
            params: dict[str, str] = {
                "series_ticker": series,
                "status": "open",
                "limit": "200",
            }
            if cursor:
                params["cursor"] = cursor
            r = await client.get(f"{KALSHI_BASE}/markets", params=params)
            r.raise_for_status()
            j = r.json()
            out.extend(j.get("markets", []))
            cursor = j.get("cursor") or None
            if not cursor:
                break
    return out


def _to_int_cents(v: object) -> int:
    """Kalshi market data returns prices as decimal-dollar strings or int cents.

    We map both to int cents [0,100].
    """
    if v is None:
        return 0
    if isinstance(v, int):
        return int(v)
    if isinstance(v, float):
        return int(round(v * 100)) if v <= 1.5 else int(round(v))
    if isinstance(v, str):
        try:
            f = float(v)
        except ValueError:
            return 0
        return int(round(f * 100)) if f <= 1.5 else int(round(f))
    return 0


def _score(
    market: dict,
    parser: NHLContractParser,
    model: NHLPredictionModel,
) -> Scored | None:
    ticker = market.get("ticker", "")
    if not parser.can_handle(ticker):
        return None
    meta = parser.parse(ticker)
    if meta is None or meta.contract_type not in (
        "stanley_cup",
        "conference",
        "division",
    ):
        return None
    yes_ask = _to_int_cents(market.get("yes_ask_dollars") or market.get("yes_ask"))
    yes_bid = _to_int_cents(market.get("yes_bid_dollars") or market.get("yes_bid"))
    if yes_ask <= 0 or yes_ask >= 100:
        return None
    try:
        full = model.predict_full(meta.raw_id, meta)
    except Exception as exc:
        logger.debug("predict failed for %s: %s", ticker, exc)
        return None
    p_model = float(full.get("probability", 0.5))
    if p_model <= 0.0 or p_model >= 1.0:
        return None
    p_market = yes_ask / 100.0
    edge = 100.0 * p_model - yes_ask
    ev_per_dollar = (p_model - p_market) / p_market if p_market > 0 else 0.0
    extra = meta.extra
    return Scored(
        ticker=ticker,
        title=market.get("title", "") or market.get("yes_sub_title", ""),
        contract_type=meta.contract_type,
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        volume=int(market.get("volume", 0) or 0),
        open_interest=float(market.get("open_interest_fp") or market.get("open_interest") or 0),
        p_model=p_model,
        p_market=p_market,
        edge_cents=edge,
        ev_per_dollar=ev_per_dollar,
        team=str(extra.get("team", "")),
    )


async def main() -> None:
    print("=" * 72)
    print("NHL FUTURES EV SCAN — Kalshi vs nhl_v1 + Bayesian (60/40 blend)")
    print("=" * 72)
    print("Local DB ends 2024-25 season — Elo is from end of last season.")
    print("Bracket is auto-built from local standings table (will warn if stale).\n")

    print("Loading model + futures simulator...")
    nhl_db = NHLDatabase()
    model = NHLPredictionModel(model_dir="models/nhl_v1", db=nhl_db)
    model.load()
    fut = model._get_futures_model()
    if fut is None:
        print("FATAL: futures model failed to initialize (Elo or bracket missing)")
        return

    # Show top Cup probabilities so the user can sanity-check the model state
    res = fut._results
    top_cup = sorted(res.cup_champion.items(), key=lambda x: -x[1])[:8]
    print(f"Model loaded. {res.n_sims:,} bracket sims. Top 8 Cup probs:")
    for t, p in top_cup:
        print(f"  {t:<5}  {p * 100:>5.1f}%")

    print("\nFetching active Kalshi NHL futures (KXNHL series)...")
    raw_markets = await _fetch_open_markets("KXNHL")
    print(f"  {len(raw_markets)} open markets fetched")

    parser = NHLContractParser()
    scored: list[Scored] = []
    for m in raw_markets:
        s = _score(m, parser, model)
        if s is not None:
            scored.append(s)

    # === Survivor-renormalized re-rank ===
    # Stale-bracket bug: model assigns probability across 16 starter teams,
    # but Kalshi only quotes ~8 teams still alive. Renormalize the model's
    # Cup probability mass over the alive set so we get apples-to-apples.
    cup_alive = {s.team: s.p_model for s in scored if s.contract_type == "stanley_cup"}
    cup_total = sum(cup_alive.values())
    cup_renorm: dict[str, float] = {}
    if cup_total > 0:
        cup_renorm = {t: p / cup_total for t, p in cup_alive.items()}
    if cup_renorm:
        print("\n  Survivor renormalization (Cup):")
        print(f"    raw sum across {len(cup_alive)} alive teams: {cup_total * 100:.1f}¢")
        print(f"    redistributing to sum to 100¢ for fair comparison")

    # Build a new scored list with renormalized Cup probs
    rescored: list[Scored] = []
    for s in scored:
        if s.contract_type == "stanley_cup" and s.team in cup_renorm:
            new_p = cup_renorm[s.team]
            new_edge = 100.0 * new_p - s.yes_ask
            new_ev = (new_p - s.p_market) / s.p_market if s.p_market > 0 else 0.0
            rescored.append(
                Scored(
                    ticker=s.ticker,
                    title=s.title,
                    contract_type=s.contract_type,
                    yes_bid=s.yes_bid,
                    yes_ask=s.yes_ask,
                    volume=s.volume,
                    open_interest=s.open_interest,
                    p_model=new_p,
                    p_market=s.p_market,
                    edge_cents=new_edge,
                    ev_per_dollar=new_ev,
                    team=s.team,
                )
            )
        else:
            rescored.append(s)
    scored = rescored

    # Sort by edge cents desc, secondary by liquidity
    scored.sort(key=lambda s: (s.edge_cents, s.open_interest), reverse=True)
    print(f"  {len(scored)} markets scored\n")

    by_type: dict[str, list[Scored]] = {}
    for s in scored:
        by_type.setdefault(s.contract_type, []).append(s)

    for ctype in ("stanley_cup", "conference", "division"):
        rows = by_type.get(ctype, [])
        if not rows:
            continue
        positive = [s for s in rows if s.edge_cents > 0.0]
        print(
            f"=== {ctype.upper().replace('_', ' ')} "
            f"({len(rows)} contracts, {len(positive)} positive-edge) ==="
        )
        header = f"{'Team':<5} {'Ask':>5} {'Model':>7} {'Edge':>7} {'EV/$':>7} {'Bid':>5} {'OI':>9}"
        print(header)
        print("-" * len(header))
        # Show all positive-edge, plus top-3 negative for context
        positive_sorted = positive[:15]
        for s in positive_sorted:
            print(
                f"{s.team:<5} {s.yes_ask:>4}¢ "
                f"{s.p_model * 100:>6.1f}¢ "
                f"{s.edge_cents:>+6.1f}¢ "
                f"{s.ev_per_dollar * 100:>+6.1f}% "
                f"{s.yes_bid:>4}¢ "
                f"{s.open_interest:>9,.0f}"
            )
        # Also show worst overpriced (negative edge bottom 5)
        neg = sorted([s for s in rows if s.edge_cents < -3.0], key=lambda s: s.edge_cents)[:5]
        if neg:
            print("  ...overpriced by market (model says less):")
            for s in neg:
                print(
                    f"  {s.team:<5} {s.yes_ask:>4}¢ "
                    f"{s.p_model * 100:>6.1f}¢ "
                    f"{s.edge_cents:>+6.1f}¢ "
                    f"{s.ev_per_dollar * 100:>+6.1f}%"
                )
        print()


if __name__ == "__main__":
    asyncio.run(main())
