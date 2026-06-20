# Odds API budget pacer

**The Odds API** ([the-odds-api.com](https://the-odds-api.com)) backs two consumers:

| Consumer | Module | What it feeds |
|---|---|---|
| Dashboard reference lines | `monitoring/opportunities/odds_client.py` (`OddsClient`) | de-vigged sportsbook consensus on the Sports page (NHL/MLB/NFL) |
| NFL odds-history ingest | `domains/nfl/ingestion/odds_ingest.py` (`OddsIngester`) | `odds_history` table for training |

They run in **separate processes** but draw from **one** monthly allowance. The
free tier is **500 requests/month, reset on the 1st at 00:00 UTC**.

## The problem this solves

Credits bill `regions × markets` per request. Before the pacer:

- the dashboard refreshed every 10 min → ~144 credits/day for one in-season
  sport → the whole 500 gone in **~3.5 days**, then every odds call returned
  `[]` (HTTP 401/429) silently for the rest of the month;
- the NFL ingester used the **per-event** endpoint (3 credits × ~16 games) on a
  game-day every-15-min timer → a single Sunday could exhaust the month in hours.

## The fix: `OddsBudget` (`monitoring/opportunities/odds_budget.py`)

A cross-process pacer both consumers consult before every billable call. It
persists the last-known quota to **`data/odds_api_budget.json`** and enforces two
limits:

1. **Reserve floor** — never spend below `reserve` (default 25) remaining.
2. **Pro-rated pace** — spread what's left across the days remaining in the UTC
   month: `daily_budget = (remaining − reserve) / days_left`. Re-derived each
   day, so under-spending early loosens later days.

`x-requests-remaining` / `x-requests-used` response headers are authoritative and
sync the state after each call. A 401/429 ("out of credits") **latches**
`remaining = 0` so we stop hammering a dead quota. Fail-open: a missing/corrupt
state file allows the call so a cold start can learn `remaining` from the first
response.

The NFL ingester also switched to the **bulk featured-odds endpoint** (one call,
`regions × markets` credits *total* — 3, not 3 × games) — ~16× cheaper, same
h2h/spreads/totals data. Historical backfill (`/historical`, 10× cost) is gated
too.

## Operator knobs (env, read by `OddsBudget.from_env()`)

| Var | Default | Meaning |
|---|---|---|
| `ODDS_API_KEY` | — | the key (in `/etc/sibyl/env` on gmk) |
| `ODDS_API_MONTHLY_LIMIT` | `500` | raise if you upgrade to a paid tier |
| `ODDS_API_RESERVE` | `25` | credits held back from the pacer |

## Inspecting state

```bash
cat data/odds_api_budget.json     # remaining / used / spent_today / period
```

Real month-to-date from the API (never prints the key):

```bash
set -a; . /etc/sibyl/env; set +a
curl -sS -D - -o /dev/null "https://api.the-odds-api.com/v4/sports/?apiKey=$ODDS_API_KEY" | grep -i x-requests
```

## Cadence

- Dashboard: the background refresh loop is unchanged (10 min) — the pacer makes
  it safe by rejecting over-pace odds fetches (rejections are free file reads).
- NFL ingest wrapper (`deploy/scripts/ingest-odds-smart.sh`): off-season skip,
  **hourly** on game day (was every 15 min), 2-hourly otherwise. The wrapper's
  `SIBYL_BIN` now prefers `/home/sibyl/sibyl/.venv/bin/sibyl` (the old hardcoded
  `/opt/sibyl/current/...` did not exist on gmk → silent exec failure in-season).

## Deploy notes

- `sibyl-ingest-odds.service` (system scope) writes `data/odds_api_budget.json`;
  it's covered by the unit's `ReadWritePaths=/home/sibyl/sibyl/data`.
- `sibyl-dashboard` (user scope) imports `sibyl` once at startup — after a pull,
  `systemctl --user restart sibyl-dashboard.service` to pick up the pacer.
- Both processes run as user `sibyl`, so they share the state file cleanly.
