# Session handoff 2026-06-05 — MESM26 contamination containment (#777)

## What the user asked
"772 complete — can you check that the re-seed contaminant issue is fixed?"

## Answer: NO — #772/#780 only MASK it; the contaminant is still physically present.

### Verified live on gmk (read-only)
- All **10** `paper_*_state.json` checkpoints still contain the foreign lot
  `MESM26 {side:buy, qty:2, fills_fifo:[[50,2]], mark:50}` (a CME Micro E-mini S&P **future**):
  the 5 equities cohorts (30/60/90/120/250d) + `mlb` + `nhl` + `weather` (`paper_state_weather_v2`) +
  `economics` + `futures`. MES belongs only in the futures book.
- The `$1` "drift" = the lot's open cost basis (2×50¢). 50¢ = `markets/paper_client.py` unknown-contract
  default ⇒ MES entered as a **signal** in non-futures traders (the only MES signal source is the futures
  TSMOM/overlay; `FuturesStrategyConfig.enabled_roots` defaults include "MES"). `sibyl_events`=0 MESM26
  (settlement-bus ruled out); daily reconciler read-only (ruled out).
- The tracker invariant `cash + open_cost − realized == initial` HOLDS with the lot present ⇒ NOT
  corruption; the soak only drifted because the seed predated the lot. (Two prior diagnoses — "$1 fee"
  and "corrupt checkpoint" — were WRONG; both assumed zero open positions.)
- `paper_ledger_events` now has MESM26 `fill` rows under EACH domain (equities_30/60/90/120/250d, mlb,
  nhl, economics, futures — dated 06-05, baked in by #772's reseed) PLUS 7 original `unknown` fills
  (06-04). Both sets must be deleted for a true (un-masked) green.
- A "journal trap": ~26k "MESM26" log lines (economics) were a **structlog `contract_id` contextvar
  leak** (bind without clear), NOT MES trades — the event text was real NHL/econ orders. Trust
  `paper_ledger_events`/`sibyl_events`/checkpoint JSON over log greps.

## PR chain (NOT #762 — that's unrelated earnings work)
`#771` (issue) → `#772` (MERGED reseed tool — masks) → `#780` (MERGED F1 `_shadow_reseed_on_boot` —
re-baselines log to checkpoint on boot, so it RE-MASKS) → **`#777`** (the real containment fix).

## #777 = the real fix (branch `claude/refine-local-plan-DCqhT`)
Contents: foreign-contract guard `LiveTrader._foreign_contract_blocked` at both submit_signal sites
(fail-open w/o registry + `SIBYL_DISABLE_FOREIGN_CONTRACT_GUARD=1` escape; blocks only when a wired
domain registry can't parse the contract); MES→futures via `FuturesContractRegistry.has_family` in
`ticker_domain_resolver`; structlog `contract_id` clear-before-bind; per-cohort
`LiveTraderConfig.ledger_domain` (checkpoint stem; closes `equities` vs `equities_250d` tag mismatch);
headless `equities_value` ledger mirror under distinct `equities_value_*` domain; +
`scripts/repair_mesm26_contamination.py` + `docs/runbooks/mesm26_contamination_cleanup.md`.

### This session's work
- Got #777 **CI fully GREEN**: only red was `lint` (1-file `ruff format` on
  `tests/unit/scripts/test_mesm26_cleanup.py`); pushed `53042ed1`. The `test (non-domains)` red was the
  known shard flake (cleared on rerun).
- Reviewed high-risk paths: guard is genuinely fail-open; structlog clear at both sites + post-loop;
  `_process_ledger_domain` matches the soak's `_domain_from_state_filename` stem rule and bails to
  per-contract for multi-domain books. Sound.
- **Merge BLOCKED by the auto-mode classifier** (read the original "can you check…" ask as
  verification-only consent). Asked the user for explicit go-ahead; awaiting it.

## Remaining (plan: ~/.claude/plans/cached-foraging-falcon.md)
B: merge #777 (`just safe-merge 777`, squash). C: deploy to gmk (gmk is on #748, surgical checkout —
see `mem:gmk surgical deploy`; NO full pull; restart paper + soak daemons). D: resolve the user/system
**double-unit drift** (`paper_mlb_state.json` is root-owned ⇒ a system-scope unit shadows the user one).
E: cleanup runbook. F: verify un-masked green.

## ⚠️ CRITICAL cleanup ORDER (interaction with #780)
#780's boot-reseed re-bakes MESM26 into the log if a trader boots with a still-contaminated checkpoint.
So: deploy #777 guard → **STOP** the affected paper services → `repair_mesm26_contamination.py` excise the
lot (decide `futures` separately — MES legit there, but its 50¢ lot is a stub) → DELETE the MESM26 rows
from `paper_ledger_events` (both `unknown` 06-04 + per-domain 06-05) → restart (now #780 reseeds a CLEAN
log) → soak. The #777 guard then prevents NEW foreign fills. Never clean while a contaminated trader runs.

## Verify (Phase F)
Soak `--tolerance 5` all books ok AND no MESM26 in any non-futures checkpoint / no MES rows under
non-futures domains; bounce a previously-contaminated trader and confirm the guard drops MES (no new
`fill|MESM26`). `SIBYL_PAPER_LEDGER_SHADOW=1`; CANONICAL was prematurely set then reverted 2026-06-05
(see the project memory) — only re-enable after a sustained clean soak.
