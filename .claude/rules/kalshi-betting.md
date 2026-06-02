# Kalshi Betting Rules

## CRITICAL: Correlated-Bet Trap

Kalshi binary markets list each contest as TWO contracts (one per outcome).
**Never recommend both sides of the same contest.** They're the same bet, doubled.

### Example (actual loss 2026-04-16)

Recommended both:
- `BUY NO 20x Blues @44¢` (expecting Utah to win)
- `BUY YES 20x Utah @46¢` (expecting Utah to win)

These are the same trade from two angles. When Blues won, **both lost** — $18 on one game, not $9 per independent bet.

### Why This Happens

The model generates a probability per contract, and naively each contract looks profitable:
- Blues NO: 67.6% prob, 18¢ edge (high edge)
- Utah YES: 67.6% prob, 16¢ edge (high edge)

But these probabilities describe the same underlying event (Utah winning). The edges aren't two independent 67% calls — it's one 67% call scored twice.

## Rules for Generating Kalshi Recommendations

1. **Deduplicate by event_ticker** — for contracts with format `SERIES-EVENT-TEAM`, extract `SERIES-EVENT` and keep the single highest-edge side per event.

2. **Binary games always list 2 contracts** — NFL, NHL, MLB, NBA, NCAA, etc. Each game has one `TEAM_A` YES contract and one `TEAM_B` YES contract. `NO on A` == `YES on B`.

3. **Multi-outcome markets** (economics Fed rates, election winners) can have multiple independent strikes. Here deduplication is more nuanced — each strike IS a separate event.

4. **Crypto scalar-bracket markets** are a **mutually-exclusive partition**, NOT independent thresholds (corrected 2026-06-02 — the bracket mis-spec fix). Each crypto event (e.g. "BTC price at 1pm") is one `less` bottom tail + many `between` brackets `[floor,cap]` + one `greater` top tail; EXACTLY ONE settles YES. So the per-bracket probabilities sum to ~1 (the event-ladder enforces this). Implications:
   - This is NOT the 2-sided doubling trap — different brackets are different outcomes, not the same bet. But they are **negatively correlated** (a partition), so do NOT Kelly-size each bracket independently as if i.i.d., and treat all brackets of one event as **one exposure unit** for position limits. Adjacent brackets share a boundary and are especially correlated.
   - `weather` strike contracts: verify per series — if scalar-bracket, same treatment.

## Detection Pattern

```python
def dedupe_binary_bets(signals: list[Signal]) -> list[Signal]:
    """Keep at most one signal per binary event."""
    by_event: dict[str, Signal] = {}
    for sig in signals:
        # Strip the last -TEAM suffix to get the event
        event = sig.contract_id.rsplit("-", 1)[0]
        existing = by_event.get(event)
        if existing is None or sig.edge_cents > existing.edge_cents:
            by_event[event] = sig
    return list(by_event.values())
```

## What to Ask Before Recommending

1. Are any two contracts from the same event (same prefix)?
2. If yes, are they on opposite sides (one YES one NO, or on different teams)?
3. If yes, keep only the highest-edge one.

## Paper Trader Caveat

The NHL/MLB/NFL market scanners currently emit signals for both teams per game. When the paper trader shows "6 positions across 3 games", treat as **3 effectively-doubled bets**, not 6 independent positions. Real Kelly sizing should be halved accordingly, or the scanner should be fixed to dedupe.
