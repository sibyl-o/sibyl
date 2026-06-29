# ADR-022: Fold the OCaml dx-paper CSP loop into a Python executor

**Status:** Accepted (2026-06-29)
**Supersedes (operationally):** the OCaml `sibyl-dx-paper.service` CSP loop
**Related:** ADR-002 (Festina), ADR-012 (deep hedger), ADR-021 (measurement-first flywheel)

## Context

The `sibyl-dx-paper` OCaml engine ran a cash-secured-put (CSP) "wheel" on Alpaca
paper options, selling OTM puts on Festina HOLD/WATCH names. A 2026-06-29
max-depth review found it structurally broken on every axis:

1. **Never traded** — 74 cycles, 0 orders. Its options-data feed universe was
   sourced from current *holdings* while its alpha gate was the Festina
   *conviction* set: disjoint by construction (a CSP enters names you do NOT yet
   hold). Fixed first in #1149.
2. **Stale, orphaned conviction IPC** — even after #1149, the conviction the
   engine read (`festina_conviction.json`, a tmpfs file) was found frozen at an
   empty snapshot, clobbered by a degraded writer, *while the real weekly
   Festina allocation ran fine, placed 6 paper orders, and persisted 299 shadow
   positions to Postgres*. The file IPC was a fragile, multi-writer, lossy
   mirror with no single source of truth and no freshness contract.
3. **Fake greeks** — `portfolio_greeks()` was hardcoded `delta=-0.25*n` (the
   SIGN WAS INVERTED — a sold put is *long* delta), `gamma=0`, `vega=0`, leaving
   the vega/gamma/CVaR risk gates as blind no-ops on a book that is genuinely
   short vega and short gamma.
4. **Crash loop** — a persistent 60s-poll loop that SIGKILLed on shutdown
   (graceful_shutdown blocked on Alpaca REST past `TimeoutStopSec`) and
   exit-1'd on connect failures, with a flat `RestartSec=600` (~10 min dark).

The cross-language file IPC was the common root: it bridged OCaml↔Python for a
value (conviction) whose authoritative copy already lived in Postgres, and it
forced the trading loop into a language with no native Alpaca SDK and a fragile
pricing path.

The external expert panel (6/7, twice) was near-unanimous: **fold the loop into
a thin Python executor that reads conviction directly from PG and computes real
greeks in-process; keep OCaml as a pricing library only.**

## Decision

Replace the OCaml CSP loop with `sibyl.execution.csp_executor` — a thin,
in-process Python executor:

- **Conviction from Postgres, not IPC.** `PgConvictionSource` reads the latest
  `festina_runs` (by `run_at`) joined to `festina_shadow_positions` (verdict ∈
  HOLD/WATCH, composite ≥ 0.60, `operator_override` precedence), behind an
  `AllocationSource` Protocol + frozen `Conviction` dataclass + a **freshness
  guard** (`StaleConvictionError`, reject runs > 8d — fail loud, never silently
  sell nothing). The `festina_conviction.json` IPC is removed from the read
  path. The executor never imports Festina's ORM.
- **Functional core / imperative shell.** Pure `decide(conviction, chains, book,
  limits, params) -> Decision{orders, rejections}` with a **first-class
  rejection for every skipped name** — "eligible names but 0 orders" is now
  always explainable (the antidote to the silent-0-orders class that hid the
  original bug). The impure shell (`FestinaCSPExecutor`) wires PG + Alpaca +
  ledger behind ports.
- **Real signed greeks** via `pricing/bs.py`: short put = +delta, −gamma,
  −vega, +theta. The risk aggregation is no longer a lie.
- **Weekly oneshot, not a poll loop.** A CSP is a weekly decision, so the
  executor is a `Type=oneshot` triggered after the weekly `sibyl-festina-execute`
  — which **eliminates the crash/shutdown/heartbeat machinery entirely** (no
  persistent process to hang or SIGKILL). Idempotent `client_order_id` =
  `run_id+ticker+expiry+strike` makes a catch-up re-fire restart-safe.
- **Scope: CSP SELLER ONLY.** No wheel / roll / assignment automation /
  covered-call leg / options sub-ledger. Money is integer cents everywhere.

## The flywheel is the wrong home for this (category error)

The CSP executor is a **rule-based strategy, not a forecast model**. The
ADR-021 measurement flywheel (settlement → `alpha_event_ledger` → scoreboard
`model_performance_series` → tournament → promotion) scores *probabilistic
forecasts* (Brier / IC / RPS). A premium seller emits no probability — wiring
its fills into that scoreboard would measure nothing and pollute the forecast
provenance store. **It is a category error and we name it as such.**

If the CSP strategy should "learn," that is a **separate** loop: a Bayesian /
bandit **parameter optimizer** over *realized per-trade expectancy* (IV-rank
threshold, delta target, DTE, conviction floor, sector cap), scored from the
executor's own `data/csp_trades.jsonl` ledger — never the forecast scoreboard.
That optimizer is deferred; this ADR only ships the executor + the clean trade
ledger it would consume.

## Cutover

1. Deploy `sibyl-csp-executor.{service,timer}` with `--dry-run` (ships safe).
2. Run 1–2 weekly cycles; verify intended orders, strikes, premiums, and greeks
   are sane and that `degenerate` (eligible but 0 orders) fires only for real
   reasons.
3. Flip the unit to `--live`, then `systemctl --user disable --now
   sibyl-dx-paper.service` (kept on disk for rollback).
4. Alert if `eligible > 0 ∧ orders == 0` (the executor flags `degenerate`).

## Consequences

- The OCaml `sibyl-dx-paper` CSP loop is retired; the OCaml DX engine remains a
  pricing/greeks library (kernel), not a trading loop.
- The disjoint-universe, stale-IPC, fake-greeks, and crash-loop classes are all
  dissolved at once.
- The executor is fully unit-tested (39 tests) behind ports; the only
  integration surface is the thin Alpaca adapter, gated by the dry-run smoke
  test.
- The degraded Festina writer that clobbers `festina_conviction.json` is left
  unfixed here (the executor no longer reads it); any *other* IPC consumer of
  that file remains affected and is tracked separately.
