# OCaml dx engine fleet → its own Alpaca paper account (2026-07-29)

**What:** the 9 OCaml `paper-alpaca` engine instances plus their order proxy were moved off the shared Alpaca paper account onto a second one, "**sibyl-dx**" (`PA3XOZNPY2Y4`, $100k, options level 3).

**Why:** `flatten_positions` (OCaml `lib/trading/trader.ml`, run by `graceful_shutdown`) read **every** broker position with **no asset-class filter**, while the startup guard `Preflight.startup_verdict` deliberately excluded `us_equity`. The account was shared with **Festina** — the ADR-002 primary production equity book. On 2026-07-29 00:29Z a healthy shutdown placed real closing orders `HWM sell 2` / `NVDA sell 3` against Festina's holdings (accepted, live, unfilled only because they were after-hours limits; cancelled by hand). Issue **#1545**.

## The units that moved

Drop-in `EnvironmentFile=/etc/sibyl/alpaca-dx.env` on:
- `sibyl-dx-paper.service` — the CSP wheel
- `sibyl-strat@.service` — **template**, so one drop-in covers all 8 arms (calendar_spread, collar, dispersion, earnings_straddle, iron_condor, protective_put, vol_arb, vrp_harvest)
- `sibyl-dx-paper-covered-call.service`
- `sibyl-options-proxy.service` — **must move with the engine**: despite the name it is the *order* path ("Sibyl options order proxy (OCaml → Alpaca paper)"), so leaving it behind would straddle reads and writes across two accounts

`/etc/sibyl/alpaca-dx.env` is `0640 root:sibyl` (matches the `/etc/sibyl/env` convention) and sets `ALPACA_API_KEY` / `ALPACA_API_SECRET` / `ALPACA_PAPER=true`. It works because a **drop-in's `EnvironmentFile=` is parsed after the unit's own**, so it wins — the same pattern `sibyl-borg-backup-offsite.service` uses (`borg.env` then `borg-offsite.env`).

All 11 stale checkpoints (`data/dx_paper_alpaca*_checkpoint.json` + covered-call) were archived at cutover so the fleet starts clean — a checkpoint describing the *old* account's positions would seed a phantom internal book.

## ⚠️ Repo gap

The drop-ins live **only** in `~/.config/systemd/user/<unit>.d/alpaca-dx.conf` on gmk. They are **not in the repo**. They should be committed to `deploy/systemd-user/` as `EnvironmentFile=-/etc/sibyl/alpaca-dx.env` (note the `-`, so dev boxes without the file don't fail) on the four units, or the split is undocumented and dies on a rebuild.

## What this does and does NOT fix

**Fixes:** cross-*class* liquidation — the fleet can no longer reach Festina's equities (or any `crypto`).

**Does NOT fix:** all 9 instances trade `us_option`, so inside the new account one engine's shutdown flatten still closes its siblings' positions. That is an **ownership** problem an asset-class filter cannot solve; it needs per-instance attribution (order_tracker / a `client_order_id` prefix / a local fill ledger). PR **#1559** scoped the flatten to `us_option` (`Preflight.flattenable_asset_class`), which closes the cross-class hole in code so it cannot recur in any account — but the intra-fleet hole is open **by design, not oversight**.

## Deliberate non-decision

**Do NOT create a third paper account for Festina.** Its live HWM (`data/festina_live_hwm.json`) carries real state; a fresh $100k account resets it and blinds the ADR-020 drawdown gate. And `festina/sleeve_nav.py` already isolates Festina's NAV in software — it exists precisely because Festina runs `--additive` (commingled). General rule this suggests: reach for broker-level separation only where software attribution *cannot* work. It could not work for the flatten (which acts on the broker's own position list — no ledger replay stops an outgoing order); it works fine for PnL attribution.

Related: `mem:handoff/_archive/session_2026-08-21_23_a7_arc_and_readjudication`.

Related: `mem:handoff/_archive/session_handoff_2026-07-30_pr-backlog-claudemd-trim`.
