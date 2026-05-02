# OCaml DX → Sibyl IPC Contract

Authoritative table of every file the OCaml DX engine and its Python producers
write to `/tmp/sibyl-dx/`, who reads them, and the rule that decides whether
absence is a bug or expected behavior.

The dashboard's "DX/Alpaca Feeds" widget on the Live page reads
`/api/ipc` which surfaces this contract: each file's `missing_reason` is the
operator-facing explanation when the file is absent. Edit the table below
when adding a new strategy or IPC file, and **mirror** the change in
`src/sibyl/monitoring/ops_dashboard.py:read_ipc_status` (the `known_files`
list at line 544 holds the runtime mapping).

## Required files (always present when DX engine + producers are running)

| File | Producer | Cadence | Stale threshold | Consumer | Notes |
|---|---|---|---:|---|---|
| `heartbeat.json` | OCaml `dx-paper.exe` | every cycle (~1s) | 60s | dashboard freshness probe | Tells us OCaml is alive and processing |
| `contract_edges.json` | `scripts/edge_scanner_service.py` | 30s | 600s | OCaml `EdgeHarvester` strategy | Kalshi+economics edges; needs Kalshi creds |
| `portfolio_greeks.json` | OCaml `dx-paper.exe` | every cycle (~1s) | 60s | dashboard / risk panel | Per-position Greeks aggregated to portfolio level |
| `options_chain.json` | `scripts/options_chain_service.py` | 300s (--interval 300) | 480s | OCaml strategy + dashboard | Alpaca options snapshot |
| `options_market_data.json` | `scripts/options_data_service.py` | 900s (--interval 900) | 1500s | OCaml strategy + dashboard | Bid/ask/last per option |

## Conditional files (present iff specific subsystems are active)

| File | Written when | Stale threshold | Consumer | Operator-facing reason when absent |
|---|---|---:|---|---|
| `halt.json` | Kill switch trips OR shutdown signal received | 86400s | DX engine startup gate | `no halt active (healthy)` |
| `vol_regime.json` | Active strategy's `on_tick` returns regime state AND `bridge_for_regime` is `Some` (e.g., vol_arb, market_maker) | 600s | risk overlay | `delta-hedge strategy doesn't classify vol regime` |
| `vol_arb_status.json` | Strategy `name = "vol_arb"` is configured | 600s | dashboard vol-arb panel | `no vol_arb strategy active` |
| `hedge_weights.json` | Strategy `name = "deep_hedger"` is configured AND NN weights file present | 86400s | OCaml deep-hedge engine | `deep-hedger NN not active (using analytical Greeks)` |
| `metrics.json` | TOML config sets `metrics.enabled = true` (every 50 cycles) | 600s | dashboard / Prometheus | `OCaml metrics module not configured` |

## Strategy → IPC file matrix

Use this when planning a new strategy or auditing an existing one. Reading
left-to-right tells you which IPC files that strategy will write.

| Strategy | Service unit | Config | Writes |
|---|---|---|---|
| `delta_hedge` | `sibyl-dx-paper.service` (Alpaca) | `configs/paper_alpaca_delta_hedge.toml` | `heartbeat`, `portfolio_greeks`, `options_chain`, `options_market_data`, `signals` |
| `vol_arb` | `sibyl-dx-deribit-paper.service` *(unit file in repo, NOT deployed to gmk yet — needs DERIBIT_CLIENT_ID/SECRET)* | `ocaml/configs/paper_vol_arb.toml` | `heartbeat`, `vol_arb_status`, `vol_regime`, `portfolio_greeks` |
| `deep_hedger` | *(no service unit yet — config exists at `paper_deep_hedger.toml` but NN weights need to be trained + bundled first)* | `ocaml/configs/paper_deep_hedger.toml` | `heartbeat`, `hedge_weights`, `portfolio_greeks` |
| `edge_harvester` | `sibyl-dx-paper.service` (consumes contract_edges from edge_scanner) | reads `contract_edges.json` | `heartbeat`, `portfolio_greeks` |

## Adding a new strategy

When you add a strategy that produces a NEW IPC file:

1. Update this doc (add a row in "Conditional files" + the strategy matrix)
2. Edit `src/sibyl/monitoring/ops_dashboard.py:read_ipc_status` — add a tuple
   `(filename, "conditional", stale_threshold_s, "<reason when absent>")` to the
   `known_files` list. The reason should match the operator-facing context here
   (don't invent a different phrasing).
3. If it's a `required` file (every running strategy must produce it), update
   the "Required" table instead and use category="required" + empty reason.
4. Add a one-line freshness assertion in the dashboard audit assertions if
   appropriate (`configs/dashboard_visual_assertions.yml`).

## Why the dashboard sometimes shows "n/a" with no red badge

Per the audit on 2026-05-01, the freshness widget got smarter: a file in the
`conditional` category that is absent is rendered as `n/a` with the
`missing_reason` inline (not as a red `missing` badge). This lets the
operator distinguish:

- "absent because of a config gap that needs fixing" (red badge)
- "absent because no strategy in the current mix produces it" (n/a + reason)

Without this distinction, the dashboard previously showed every conditional
file as red `missing` and trained operators to ignore the column.

## Verification

```bash
# Live freshness state
ssh gmk "curl -s -H 'X-API-Key: $TOKEN' http://localhost:8271/api/ipc | jq ."

# Manually verify a producer is alive
ssh gmk "ls -la /tmp/sibyl-dx/contract_edges.json"
ssh gmk "systemctl --user status sibyl-edge-scanner --no-pager"

# Dry-run any producer (read-only)
ssh gmk "cd /home/sibyl/sibyl && set -a && source /etc/sibyl/env && set +a && \
  .venv/bin/python scripts/edge_scanner_service.py --config configs/paper_harvester.toml --once"
```
