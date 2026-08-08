# Session 2026-08-06 (evening) → 2026-08-08 — incident backlog, a dead watchdog, the first completed pre-registered verdict

## Headline outcomes
- **Incidents 53 → 5.** Fleet at **0 failed units** in both systemd scopes.
- **MLB `mlb_20260712` REVOKED** — the system's first completed pre-registered promotion verdict, and it was a **FAIL**.
- Merged: **#1722, #1723, #1727, #1730, #1733, #1737, #1742, #1758, #1759, #1760, #1763, #1765**. Issue **#1764** = MLB post-mortem.

## The one mistake behind the backlog: a projection treated as the record
PG `incidents` is the SoR; GitHub Issues + Slack are projections. Three root causes, one confusion:
1. **Accumulation (#1722)** — `scripts/unit_liveness_sweeper.py` used `due` for BOTH "should I alert" and "what does the alert say", so findings in cooldown were invisible while still failing. Split into `reported` (all effective) vs `batch` (triggering); cooldown stamps `batch` only. ⚠️ Do NOT "fix" the `finding(s)` pluralization or truncate `reported` — the signature canonicalizer strips NUMBERS, not words, so either edit re-shards one incident into many.
2. **Recovery orphan (#1723)** — `paper_daemon_recovered` was dropped by the severity gate before reaching the store, so `paper_daemon_down` rows could never close. Bridge moved ABOVE `notify_events` + dedup. `WebhookConfig.incident_severities` deleted outright (nothing set it; an inert knob is a trap).
3. **Unreadable projection (#1727)** — the projector rendered the CANONICALIZED signature (`<n>` for every number, from `incident_signature.py:189`) as the operator payload. Added `_observed_values()` + dynamic fences; the store upsert now refreshes payload but NEVER erases it (`CASE WHEN EXCLUDED.payload = '{}'::jsonb THEN incidents.payload …`).

## A watchdog that had never worked (#1730, #1742)
Alert scripts exited **1 on detection** → systemd FAILED → the sweeper filed an incident about the WATCHDOG on every real alert (16 of 22 open rows). And `set -euo pipefail` renders a CRASH as 1 too, so "found a problem" and "I am broken" were one state.

New vocabulary: **0** clean · **2** detected · **1** broken (reachable ONLY via `trap 'exit 1' ERR`).
- **`set -eEuo`, not `-euo`** — without `-E` the ERR trap is not inherited into functions, so a helper exiting 2 propagates 2 and `SuccessExitStatus=2` reads a crash as a successful catch.
- `sibyl-ipc-staleness.service` carried **`SuccessExitStatus=1 2`** = the same defect mirrored (a crashed script reported as success). Tightening to `2` turned it red **within 60 seconds** — the script had been dying on an unset `HOME` under systemd's root context. Stated as the observable: **every run inside journald's retention window (floor 2026-08-04) failed this way and there is no record of a clean one.** The unit predates the window, so "it never once worked" is an inference the available evidence cannot establish — do not repeat it as measured.

## MLB: the first completed pre-registered verdict (#1764)
`mlb_20260712` hit n=100/100 on ADR-025 look-1 and missed BOTH legs: Δ**+0.0139** excess vs market (bar +0.01) AND Brier **0.2592** > the 0.25 ceiling. Bar written 2026-07-15, untouched after seeing data. Revoked to `deprecated` in PG; timer `sibyl-adr025-mlb-look1` disabled.

**Two execution traps, both recorded:**
- **Trap A** — an env-less gmk CLI revoked the **JSON mirror**, not PG; the assertion passed in the wrong universe. Always `set -a; . /etc/sibyl/env` and assert `SIBYL_REGISTRY_BACKEND == "pg"` before any registry op.
- **Trap B** — gmk carries TWIN configs `/etc/sibyl/paper-mlb.toml` (HYPHEN, live) and `paper_mlb.toml` (dormant, pins mlb_v2) with opposite semantics. **Only the unit's ExecStart says which is live.** The dormant twin should be deleted (#1623 class).

**Live config is deliberately PINNED** to `models/mlb_20260712` — `get_production("mlb")` is now None and `cli/factory._resolve_model_dir` raises on an unresolvable sentinel, so un-pinning would crash-loop the paper book and strand ~10 open positions (settles run in-daemon).

## #1765 — the restore instruction became machinery, not a memory
`auditing/checks/models.py::check_paper_configs_follow_registry` asserts a paper config carries a sentinel **iff** its domain has a resolvable model, and fires `block_deploy` on gmk (`SIBYL_AUDIT_ENFORCE_PROD=1`) the moment a successor promotes while the config stays pinned. Five states, not four:

| config | registry | verdict |
|---|---|---|
| sentinel | production exists | OK |
| **pin** | **production exists** | FAIL — severed wire, gate flips never reach the daemon |
| sentinel | nothing resolvable | FAIL — crash-loop on next restart |
| pin | no production | OK — the deliberate post-revocation state (MLB today) |
| **pin** | **path missing on disk** | FAIL — the fifth state, found by panel |

Panel (7 legs, unanimous): **`@paper_active` resolves a FALLBACK CHAIN** (`get_paper_active` OR `get_production`) — treating all sentinels alike would cry crash-loop at a daemon that starts fine. `@production` deliberately does NOT consult the fallback. `_live_config_path` reads the config from **ExecStart**, strips comment lines first (a commented-out `--config` in a drop-in would otherwise win the regex).

Live-verified on gmk 2026-08-08: `3 sports paper config(s) correctly wired`, via both the direct call and `sibyl audit pipeline`.

## Also merged
- **#1760** (closes #1682): `SettlementEvent` compared a **side-relative** prob against a YES-space outcome, so every correct NO prediction scored as a miss. Premise proved at `trading/directional.py:~1010` (`model_prob = 1.0 - model_prob` on the NO branch). Added `prob_yes` (returns None when side unknown — never a guess) + Fisher-z CI gating + symmetric Brier lower-bound gate.
- **#1734 (NOT fixed, diagnosed)**: `uv lock --check` runs AFTER `setup-sibyl-venv`, whose bare `uv sync` heals the lock first — the gate **cannot fail**. Reproduced empirically. Fix = `uv sync --locked`, or move the check before checkout.
- **#1758**: pip-audit covered base deps only (~74% of the installed surface unscanned). Per operator: prod extra **advisory**, base deps stay **blocking**.

## Still open
- **#1734** vacuous lock check (diagnosed, unfixed).
- **#1724** dx-paper stale latch — deferred to the other session's M2/§8 decision.
- Dormant twin `/etc/sibyl/paper_mlb.toml` should be deleted.
- `sibyl-daily-digest` needs `ssh gmk && claude /login` (known 401).
