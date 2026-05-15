# 09 — OpenClaw integration & chat_ops

OpenClaw is the gateway-and-runner substrate that lets the operator approve actions from Telegram. It's the "human-in-the-loop" half of ADR-005 — autonomous loop runs by default; live-capital changes wait for a Telegram tap.

## Components

```mermaid
flowchart LR
  AUTO[Auto-actor<br/>autopilot / tournament] -->|writes| CA[chat_actions PG<br/>migration 009]
  CA -->|AFTER INSERT trigger<br/>pg_notify| NL[notify_listener.py<br/>ChatActionsListener]
  CA -->|LISTEN/NOTIFY| TP[telegram_poller.py<br/>sibyl chatops poll]
  TP -->|send inline-kb msg| TG[Telegram bot<br/>@sibyl_gmk_bot]
  TG -->|callback_query| TP
  TP -->|confirm/deny| CA
  CA -->|publish_sync via event_hook| LV[LiveEventBus<br/>portal_routes.py:149]
  LV -->|/ws/live| WB[Browser tabs]
  CA -->|consumable.mark_consumed| HC[halt_consumer.py<br/>festina/gate_chat.py]
  HC --> CMD[downstream commands]
```

## Schema

`migrations/versions/009_chat_actions.py` + `010_chat_actions_notify.py`:

| Field | Notes |
|---|---|
| `id`, `kind`, `payload` (JSONB), `status`, `created_at` | core |
| `requested_by`, `session_id` | actor tracking |
| `expires_at`, `expired_at` | TTL + cleanup |
| `telegram_message_id` | for edit-on-resolve |
| `resolved_by`, `resolved_at`, `resolved_reason` | resolution |
| `consumable_at`, `consumed_at`, `consumer_id` | one-shot consumption |
| index: pending kind+status+expires_at; consumable kind+status+resolved_at; session_id+kind+requested_at | |

`010` adds `AFTER INSERT/UPDATE trg_chat_actions_notify` → `pg_notify('chat_actions_changed', payload)`.

## VALID_KINDS

`chat_ops/actions.py:42`:

```python
VALID_KINDS = frozenset({"HALT", "GATE", "TRADE", "PROMOTE", "DEPRECATE"})
```

| Kind | Producer | Consumer | Status |
|---|---|---|---|
| `HALT` | RiskManager / `cli/kill_switch_cli.py` | `risk/halt_consumer.py` | **W** — verified by 2026-05-14 audit halt-panel reproduction |
| `GATE` | `trading/festina/gate_chat.py:request_gate_actions` | Festina gate before order placement | **W** — Festina-only caller |
| `TRADE` | TBD (verbatim purpose unclear in inventory) | `cli/chatops_cli.py` resolve | **Unverified** — needs gmk caller-trace |
| `PROMOTE` | `EquityTournament.auto_promote_eligible` | `cli/lessons_cli.py emit` + registry mutate | **W** — wired since shadow-promotion landed |
| `DEPRECATE` | `auto_promote_eligible` 24h rollback path | registry mutate | **W** |

## OpenClaw gateway

`docs/openclaw/cross-machine-pairing.md`:
- NucBox-side: `openclaw-gateway.service` (user mode), bind loopback 127.0.0.1:18789, tailscale-served at `gmk.pug-nessie.ts.net`, paired to Telegram bot locked to single user 5528870359
- Healthcheck every 2 min via `openclaw-healthcheck.timer` + `scripts/openclaw_healthcheck.sh`; alerts via Telegram on red
- Auto-update daily 05:00 via `openclaw-autoupdate.timer`
- Pairing config: `~/.openclaw/openclaw.json`
- Auth state: `~/.openclaw/agents/main/agent/auth-state.json`

Audit programmatic check `config/openclaw.json/openclaw_model_primary` confirms the file exists on gmk; INFO-ok in container (off-host).

## Value-add audit

Per the user's prompt: *"verify openclaw is integrated for best value add"*.

| Path | Value-add | Verdict |
|---|---|---|
| `HALT` from auto-actor | Operator can manually halt a tripped strategy from phone without SSH. Critical during weekend outages. | **HIGH** — keep |
| `GATE` for Festina | Operator reviews/overrides each ticker's HOLD/WATCH/TRIM/EXIT verdict before execute. Closes the loop on human accountability per ADR-002 §3. | **HIGH** — keep |
| `PROMOTE` / `DEPRECATE` shadow→prod | 24h rollback safety net + non-blocking auto-promote ramp. Phone-resolvable. | **HIGH** — keep |
| `TRADE` | Unclear current usage; placeholder for ad-hoc operator-triggered trades? Needs investigation. | **VERIFY** |
| `INTAKE` (`research/voice_intake.py` + `photo_intake.py`) | Voice/photo intake → HYPOTHESIS tickets. Not in VALID_KINDS — different mechanism via `data/intake/` dir + `_safe_source_name` allowlist. | **HIGH** — keep |
| `SCRAPE` | Operator-triggered scraper runs (KOL Twitter / Reddit / arXiv). | **MEDIUM** — keep, but verify scraper-run frequency vs auto |

**Recommendation: no removal of approved kinds.** OpenClaw is a load-bearing safety mechanism for live-capital decisions; all 5 kinds have a defensible reason to require human-in-the-loop. The only `TRADE` kind needs clarification — if no production caller writes it, deprecate per Phase B item #19.

## Cross-machine pairing

Per `docs/openclaw/cross-machine-pairing.md`:
- NucBox-side fully configured (gateway / Telegram / pairing)
- Mac-side pairing pending. Operator runs:
  ```bash
  npm i -g openclaw
  openclaw devices pair --gateway wss://gmk.pug-nessie.ts.net/
  ```
- Then on NucBox: `openclaw pairing approve devices <CODE>`

**Status: NucBox ready, Mac pending operator action.** Per ADR-005 / autonomous-loop design, the Mac side isn't required for the production loop — only for issuing commands locally from the Mac.

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| OC1 | WARN | `VALID_KINDS = {"HALT", "GATE", "TRADE", "PROMOTE", "DEPRECATE"}` — `TRADE` kind has no obvious production caller. Either deprecate the kind or document a use case. Phase B item #19. | `chat_ops/actions.py:42` |
| OC2 | INFO | OpenClaw is structurally correct per `docs/openclaw/cross-machine-pairing.md`: loopback-bound gateway, Tailscale-served, single-user-locked Telegram, 2min healthcheck, daily auto-update. No public exposure. | `docs/openclaw/cross-machine-pairing.md`, `deploy/systemd-user/openclaw-*.timer` |
| OC3 | INFO | LISTEN/NOTIFY wiring is symmetric: `chat_actions_changed` fires on every INSERT/UPDATE regardless of producer (Telegram poll / CLI / festina-gate-chat). Cross-process callers need no code changes. | `chat_ops/notify_listener.py:CHANNEL` |
| OC4 | INFO | Telegram callback is long-poll (timeout=25s) because gmk is Tailscale-only. Avoids webhook routing complexity. Last-seen offset persisted atomically in `data/chat_ops/telegram_offset.txt`. | `chat_ops/telegram_poller.py:25-32` |
| OC5 | INFO | Production hardening: `_safe_source_name` allowlist (chat-ops portal) only accepts `[alnum-_.]` — rejects path-traversal probes. Verified by 2026-05-02 audit W2 LOW. | `monitoring/portal_routes.py` |
