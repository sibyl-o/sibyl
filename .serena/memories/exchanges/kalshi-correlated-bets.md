# Kalshi Correlated-Bet Trap

**Critical rule for all Kalshi recommendations:** Never recommend both sides of the same binary contest.

## The Problem

Kalshi binary markets list each game as TWO contracts (one per team):
- `KXNHLGAME-26APR16STLUTA-STL` — "Do the Blues win?"
- `KXNHLGAME-26APR16STLUTA-UTA` — "Does Utah win?"

These are mathematically identical trades from two angles:
- `BUY NO on STL` = "Blues lose" = "Utah wins"
- `BUY YES on UTA` = "Utah wins"

They always settle identically. Taking both does NOT diversify — it doubles exposure to the Utah-wins outcome.

## Real Incident (2026-04-16)

User had $100 on Kalshi, ran NHL model which generated 6 signals across 3 games. I recommended 4 of them including both:
- `BUY NO 20x STL @44¢` (-$8.80 cost)
- `BUY YES 20x UTA @46¢` (-$9.20 cost)

STL beat Utah → BOTH positions lost = $18 on one game outcome, not two.

## Detection Logic

For Kalshi NHL contracts with format `KXNHLGAME-{DATE}{AWAY}{HOME}-{TEAM}`:
1. Parse `event_ticker` = everything before the last `-`
2. Two signals with same `event_ticker` but opposite sides (NO + YES on opposite teams) = correlated bet
3. Keep only the single highest-edge side within each event

```python
def dedupe_correlated(signals: list[Signal]) -> list[Signal]:
    """Keep at most one signal per event_ticker."""
    by_event: dict[str, Signal] = {}
    for sig in signals:
        # Parse event ticker (strip trailing -TEAM suffix)
        event = sig.contract_id.rsplit("-", 1)[0]
        if event in by_event:
            # Keep highest edge only
            if sig.edge_cents > by_event[event].edge_cents:
                by_event[event] = sig
        else:
            by_event[event] = sig
    return list(by_event.values())
```

## Where This Applies

**All binary markets:**
- NHL, NBA, NFL, MLB, NCAA (game outcomes — two-sided)
- Economics (Fed decisions — multiple mutually-exclusive strike levels)
- Elections (candidate A wins/loses)

**Does NOT apply to:**
- Crypto strike contracts (BTC above/below $X at different strikes — each strike is an independent event)
- Weather ranges (temp > X vs temp < Y at different thresholds)

## Paper Trader Impact

The NHL market scanner currently generates signals for BOTH teams per game. When you see "signals=6, positions=6" on 3 games, that's 3 effectively-doubled bets, not 6 independent positions. This is a bug — the scanner should dedupe before emitting to the trader.

## Files to Fix

- `src/sibyl/domains/nhl/market_scanner.py` — add correlation deduplication
- `src/sibyl/domains/mlb/market_scanner.py` — same fix for MLB
- `src/sibyl/domains/nfl/market_scanner.py` — same for NFL
- Any Kalshi binary domain should inherit this logic

Until fixed, human recommendations must manually dedupe before placing orders.
