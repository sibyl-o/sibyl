# Runbook: ADR-020 Phase-0 — First Live Equities Order

**Status:** Pre-flight checklist (operator-gated; not automated)
**Implements:** [ADR-020 §Phase 0](../adr/020-equities-live-routing-path.md) — one manual, capital-bounded live equities order.
**Last account snapshot:** 2026-06-20 (read-only, via Public.com MCP). Re-verify before acting — balances drift.

This is the smallest defensible live step: a single, capital-bounded, manual `sibyl festina execute --live` order. It places **real money**. The system is *capable* of this today with zero code changes — which is exactly the hazard this runbook guards: the only built-in guardrails are a CLI prompt and two dangerous defaults.

---

## ⚠️ Account reality — verify first

Phase 0 routes to **Public.com** (`festina execute --live` → `PublicClient`). As of the 2026-06-20 snapshot, account `${PUBLIC_ACCOUNT_ID}` is **not a clean test slate**:

| | |
|---|---|
| Total equity | ~$22,107 |
| Positions | **26** (~$20,599 stock) |
| Open orders | **2** (see below) |
| Cash | $1,508 — but **cash-only buying power = $0.00** |
| Margin buying power | ~$27,260 |

**Three facts that override a naive "run a small order":**

1. **Liquidation risk.** The default `--closeout-outside` makes Festina own the *whole* account and EXIT every non-Festina position — including the big winners (SPCX ~$5.1k, SNDK ~$3.7k, MU ~$3.5k, WDC ~$2.3k, ASML/TSM/TXN/DIOD ~$1.3–1.5k each). **`--additive` is mandatory.** Forgetting it is a five-figure accident.
2. **Universe overlap.** The small fractional holdings (SBUX, KO, PM, MO, DUK, VZ, ABBV, CVX, XOM, …) are exactly Festina's large-cap-value picks and appear in recent Festina briefings. A live run *adds to / interacts with* names you already hold; reconciliation cannot cleanly separate "Festina's" SBUX from a pre-existing one.
3. **No free cash → margin.** Cash-only buying power is $0 (the 2 open orders reserve ~$3.4k). Any new buy draws on **margin** (borrowed money) — the wrong footing for a first cautious test.

**The 2 open orders** (resting deep-below-market dip-buys, placed 2026-06-16; not Festina names, but they reserve the cash):

| Symbol | Side | Qty | Limit | Market (snapshot) | Reserves |
|--------|------|-----|-------|-------------------|----------|
| MU | BUY LIMIT | 2 | $850 | ~$1,152 (−26%) | ~$1,700 |
| SNDK | BUY LIMIT | 1 | $1,715 | ~$2,209 (−22%) | ~$1,715 |

### Recommendation: isolate the test capital first

Do **not** run the first live order against this account as-is. Pick one:

- **(A) Recommended — clean/separate capital.** A dedicated sub-account or a small fresh cash deposit ($500–1,000) not commingled with the 26 positions. A forgotten flag then can't touch the existing book, and buys use real cash, not margin. (Cancelling the 2 dip-buy orders frees ~$3.4k of buying power if you want cash in *this* account.)
- **(B) If you must use this account** — only with `--additive`, only after a `--dry-run` read line-by-line, accepting margin + universe overlap.

---

## Checklist (once capital is isolated)

### 1 — Credentials & host
- [ ] `PUBLIC_API_SECRET` + `PUBLIC_ACCOUNT_ID` set on the host you'll run from (gmk).
- [ ] Run from an **interactive ssh session** — the `--i-mean-it` flow has a `typer.confirm` y/N prompt that needs a TTY (a non-interactive command aborts on EOF).
- [ ] The cron is unchanged (`sibyl-festina-execute.service` stays `--paper`). Phase 0 is manual only.

### 2 — Manual safety the system will NOT do for you (per ADR-020 §safety)
- [ ] `--halt-drawdown` is **inert** on this path (`current_drawdown_pct` hardcoded 0.0) — *you* are the drawdown monitor. Write down your stop.
- [ ] The KillSwitch / 6-layer RiskManager do **not** run on the Festina order path — manually confirm no active fleet halt before running.
- [ ] The §7 promotion gate is decorative — this is operator judgment, not a system interlock.

### 3 — DRY RUN first (mandatory; places nothing)
```
sibyl festina execute --live --i-mean-it \
  --capital 500 --max-position 0.10 --max-positions 5 \
  --min-trade 50 --max-orders 5 --additive --dry-run
```
- [ ] Read the printed plan line by line: exact tickers, sides, dollar sizes.
- [ ] Confirm it does **not** EXIT any of the 26 existing positions (with `--additive` it shouldn't — verify).
- [ ] Confirm every BUY is a name + size you accept.

### 4 — The live order (only after the dry run looks right)
```
sibyl festina execute --live --i-mean-it \
  --capital 500 --max-position 0.10 --max-positions 5 \
  --min-trade 50 --max-orders 5 --additive
```
- [ ] `--additive` present (re-check — the account-saving flag).
- [ ] `--capital 500` present (**default is $100,000** — never omit).
- [ ] No `--skip-gate` (keep the FestinaRiskGate on).
- [ ] Answer the y/N prompt deliberately.

### 5 — Verify & reconcile (immediately after)
- [ ] Fills landed at sane prices (Public app / `get_fills`).
- [ ] New positions match the dry-run plan (count, names, sizes).
- [ ] The 26 pre-existing positions are **untouched**.
- [ ] `sibyl festina tca` shows the realized slippage/turnover for the run.

### 6 — Abort / exit
- [ ] Because the run is `--additive`, Festina will **not** auto-exit these on a later run — to unwind, sell the specific names manually in Public (or via a deliberate, dry-run-first follow-up).

---

## Flag reference (verified against `cli/festina_cli.py`, 2026-06-20)

| Flag | Default | Phase-0 value | Why |
|------|---------|---------------|-----|
| `--paper/--live` | `--paper` | `--live` | route to Public.com |
| `--i-mean-it` | off | **on** | required second confirm for `--live` |
| `--capital` | **$100,000** | `500` | hard exposure bound — never omit |
| `--closeout-outside/--additive` | `--closeout-outside` | **`--additive`** | else liquidates the 26 positions |
| `--max-position` | 0.05 | 0.10 | per-name weight cap (≤$50 at $500) |
| `--max-positions` | 20 | 5 | small book |
| `--min-trade` | $50 | 50 | skip dust |
| `--max-orders` | 50 | 5 | FestinaRiskGate order cap |
| `--dry-run` | off | **on (first)** | preview the plan, place nothing |
| `--skip-gate` | off | off | keep the risk gate on |
| `--halt-drawdown` | 0.15 | (inert) | gate is dead — see §2 |

## See also
- [ADR-020: Minimal Defensible Equities Live-Routing Path](../adr/020-equities-live-routing-path.md)
- `sibyl festina tca` — net-of-cost readout for verifying the run
