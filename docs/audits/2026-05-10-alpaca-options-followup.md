# Alpaca options unblock — closure status (post-2026-05-10)

Closes the A1–A7 line items from the 2026-05-09 strategic synthesis
(branch `docs/strategic-synthesis-2026-05-09`). Lives outside that doc
so the closure is visible from any branch.

## A1–A7 status

| # | Description | Status | Commit |
|---|---|---|---|
| A1 | Parse `asset_class` from Alpaca `get_positions` response | ✅ | `bbecd86d` (cherry-pick of `f4e172a4`) |
| A2 | AlpacaReconciler reads `pos.domain` instead of hardcoding equities | ✅ | `8212dfe4` (cherry-pick of `9fb1bf80`) |
| A3 | Optional `alpaca_options_reconciler.py` split | **N/A** — A1+A2 land cleanly in the existing reconciler; no need to split until cadence/auth diverges |
| A4 | Add `asset_class: str \| None = None` to Python `PositionEntry` | ✅ | `17f06f64` (incl. schema bump positions=2 + 4 round-trip tests) |
| A5 | Mirror `asset_class : string option [@yojson.option]` in OCaml | ✅ | `dba903a9` (incl. schema bump + 2 OCaml round-trip tests) |
| A6 | Tag positions by `asset_class` in `OptionsPositionTracker` | ✅ | `eab2831b` (carries field forward + skips non-option entries — guards against the OCC-shape heuristic ingesting equities like "ARMC" as calls) |
| A7 | Verify dashboard `/api/portal/positions/ledger` returns mixed equities+options | ⏳ Verification step (operator-runnable below); no code change needed |

## F1 — deferred (out of scope for this slice)

> F1: Verify IBKR options Greeks pipeline writes to `positions_ledger`
> as `domain="options"`.

**Status: blocked.** No `IBKRReconciler` exists in
`src/sibyl/positions/reconcilers/` (only `alpaca/`, `kalshi/`, and
`paper/`). IBKR option **market data** flows via
`OptionsDataWriter → /tmp/sibyl-dx/options_market_data.json` (commit
`4edcb095`), but IBKR option **positions** never reach `positions_ledger`
at all today.

To unblock F1:
1. Create `src/sibyl/positions/reconcilers/ibkr.py` modeled on
   `alpaca.py`.
2. Have it infer `domain` from IBKR `secType`: `OPT` → `"options"`,
   `STK` → `"equities"`, `FUT` → `"futures"`, `CRYPTO` → `"crypto"`.
3. Cron alongside the existing 10-min positions reconciler.

Estimated effort: ~3 hours including tests + dashboard verification.
Out of scope for this slice; tracked for a future session.

## Operator verification (A7)

Run after the next 10-minute reconciler cron fires on gmk:

```bash
# 1. Mixed equities + options in positions_ledger:
ssh gmk "psql -h 127.0.0.1 -U sibyl -d sibyl -c \"
  SELECT domain, broker, COUNT(*) FROM positions_ledger
  WHERE broker='alpaca' GROUP BY 1,2 ORDER BY 1;
\""
# Expect rows like:
#  domain  | broker | count
#  --------+--------+------
#  equities| alpaca | N
#  options | alpaca | M

# 2. Dashboard endpoint groups by domain:
curl -s "https://sibyl.oldham.io/api/portal/positions/ledger" \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-API-Key: $ANALYST_KEY" | jq '.summary.by_domain'
# Expect both "equities" and "options" keys

# 3. Schema-version handshake at v2:
ssh gmk "jq '.positions' /tmp/sibyl-dx/schema_versions.json"
# Expect 2 (after OCaml DX restart picks up the new schema_versions.ml)

# 4. Python round-trip locally (sanity):
uv run python -c "
from sibyl.ipc.message import PositionEntry, PositionLedger, position_ledger_from_json
e = {'instrument':'AAPL250620C00150000','quantity':1,'avg_price_cents':525,
     'delta':0.42,'updated_at':'2026-05-10T12:00:00Z','asset_class':'us_option'}
ledger = {'positions':[e],'total_equity_cents':525,'net_delta':0.42,
          'updated_at':'2026-05-10T12:00:00Z','source':'dx'}
back = position_ledger_from_json(ledger)
assert back.positions[0].asset_class == 'us_option'
print('OK')
"
```

## Why the rebase preserved authorship

The two commits from `fix/alpaca-options-domain` (A1, A2) were
cherry-picked onto the current branch rather than merged. Cherry-pick
preserves the original author/date/message, so when this branch lands
on `main` the contribution still shows as the user's original Sat May 9
commits. The branch can be deleted from `origin` whenever convenient.
