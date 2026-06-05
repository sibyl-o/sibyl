# Chat Ops

Telegram-mediated operator-approval substrate: a PG-backed `chat_actions` queue that lets autonomous trading paths request a human decision (halt, trade, gate verdict, model promote/deprecate, PR merge, alert ack) and receive the answer asynchronously via inline-keyboard button taps — no CLI shellout, no OpenClaw round-trip. Producers `request()` an action and later poll for the resolution; a long-poll daemon delivers the message and feeds the tap back into the queue; a `LISTEN/NOTIFY` listener fans state transitions out to the dashboard in real time.

## Architecture

```
  Producer (LiveTrader / KillSwitch / festina gate /
            tournament auto-promote / WebhookNotifier)
        │  ChatActions().request(kind, payload, expires_in_seconds)
        ▼
  ┌──────────────────────────────────────────────┐
  │  chat_actions  (PG table, migration 009)      │
  │  status: pending → confirmed|denied           │
  │                  → consumed | expired         │
  └──────────────────────────────────────────────┘
        │ undelivered_pending()              ▲ confirm()/deny()
        ▼                                    │
  ┌──────────────┐   sendMessage      ┌──────────────┐
  │ TelegramPoller│ ───────────────▶ │   Telegram    │
  │ (deliver loop)│   + inline kb    │   operator    │
  │              │ ◀─────────────── │  taps button  │
  │ getUpdates    │   callback_query └──────────────┘
  │ long-poll 25s │   "<id>:<verb>"
  └──────────────┘
        │ (separate process)         AFTER INSERT/UPDATE trigger
        ▼                            (migration 010) → pg_notify
  Producer polls consumable()        │ chat_actions_changed
  → mark_consumed(outcome)           ▼
                              ┌──────────────────┐
                              │ ChatActionsListener│ → LiveEventBus
                              │ (dashboard thread) │   (browser tabs)
                              └──────────────────┘
```

Two independent fan-out paths to the operator's screen: the **Telegram poller** (delivery + button capture) and the **PG `LISTEN/NOTIFY` listener** (dashboard live-update). Both are best-effort; if either is down the browser falls back to 30s polling and Telegram delivery resumes on the next tick.

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `actions.py` | `ChatActions` CRUD over the `chat_actions` PG table + `ChatAction` row dataclass. Producer side (`request`, `request_alert`, `record_auto_executed`), resolver side (`confirm`/`deny`, atomic "only-if-pending"), consumer side (`pending`, `consumable`, `mark_consumed`, `undelivered_pending`, `expire_pending`), session helpers (`session_cumulative_notional`, `list_recent`). Defines `VALID_KINDS`, `VALID_STATUSES`, `TERMINAL_STATUSES`. Optional `event_hook` fans transitions to an in-process bus (swallowed on error). |
| `telegram_poller.py` | `TelegramPoller`: single-process poll-and-deliver daemon. `deliver_pending()` sends undelivered rows + stamps `telegram_message_id`; `process_callbacks()` long-polls `getUpdates` for `callback_query` taps, parses `<action_id>:<verb>`, routes to `confirm`/`deny`, edits the original message, `answerCallbackQuery`. Resumable via on-disk update offset. `run_once()` / `run_forever()`. |
| `telegram_sender.py` | Stateless Bot API sender. `send_telegram_with_inline_kb()` renders a themed `ChatAction` body + per-kind inline keyboard (`KIND_KEYBOARDS`, `build_inline_keyboard`); `send_telegram_text()` for fire-and-forget informational messages. Token/chat-id resolution (`_resolve_token`/`_resolve_chat_id`) with env → OpenClaw-config precedence. Returns `SendResult`, never raises. |
| `notify_listener.py` | `ChatActionsListener`: daemon thread that `LISTEN`s on `chat_actions_changed` and dispatches each notification (via `loop.call_soon_threadsafe`) to a callback — the portal's `LiveEventBus.publish_sync`. Bounded connect/LISTEN timeouts, exponential reconnect backoff (cap 30s), fail-soft if PG is unreachable. Module-level singleton (`get_listener`/`set_listener`/`reset_listener`). |
| `themes.py` | `Theme` frozen dataclass + named presets (`bloomberg`, `alert`, `digest`, `compact`, `html`). Header/subheader/bullet/pill/code decorators in the theme's `parse_mode`; MarkdownV2 escaping (`_md_escape`) preserves code spans. `get_theme(name)` falls back to the default. Pure data, no network coupling. |
| `chat_bg.py` | Operator chat-background / theme deep-links. Composes `tg://bg?slug=` / `tg://addtheme?slug=` (+ `https://t.me/...` mirrors), curated slugs in `CURATED_SLUGS`, and a one-tap `url`-button apply message (`send_background_message`). |

## Action Kinds & Keyboards

`VALID_KINDS = {"HALT", "GATE", "TRADE", "PROMOTE", "DEPRECATE", "ALERT", "PR"}`. Each kind has a per-kind inline keyboard in `KIND_KEYBOARDS`; verbs encode into `callback_data` as `"<action_id>:<verb>"`:

| Kind | Producer → Consumer | Verbs |
|------|---------------------|-------|
| `HALT` | kill-switch CLI / `risk/halt_consumer.py` | `confirm` / `deny` |
| `GATE` | `trading/festina/gate_chat.py` → Festina order gate | `hold` / `watch` / `trim` / `exit` (recorded in `consumed_outcome.verb`) |
| `TRADE` | `execution/trade_approval.py:TradeApprovalGate` | `confirm` / `deny` / `skip` |
| `PROMOTE` | `research/tournament.py:auto_promote_eligible` → model registry | `confirm` / `hold` / `deny` |
| `DEPRECATE` | `research/tournament.py` (24h rollback) → registry | `confirm` (deprecate) / `deny` (keep) |
| `ALERT` | `WebhookNotifier` (severity ≥ warning) — operator ack is OPTIONAL | `confirm` / `deny` |
| `PR` | autonomous dev loop (PR needing a human decision) | `confirm` (merge) / `deny` (close) |

`confirm` and the GATE/PROMOTE verbs (`hold`/`watch`/`trim`/`exit`) resolve to `confirmed`; `deny`/`skip` resolve to `denied`. Unknown kinds fall back to a generic confirm/deny keyboard so a stuck action is always resolvable.

## Operative knobs / thresholds / gotchas

- **Schema lives in migration 009** (`chat_actions` table); the `LISTEN/NOTIFY` trigger `trg_chat_actions_notify` on channel `chat_actions_changed` is **migration 010**; `ALERT` kind added via **migration 021**. (The module-map hint's "011-ish" is approximate — source says 009/010/021.)
- **Credentials** (`telegram_sender._resolve_token` / `_resolve_chat_id`), in precedence order:
  - token: explicit arg → `TELEGRAM_BOT_TOKEN` env → OpenClaw config `channels.telegram.botToken`
  - chat-id: explicit arg → `TELEGRAM_USER_ID` / `SIBYL_TELEGRAM_USER_ID` env → OpenClaw `allowFrom[0]`
  - OpenClaw config path overridable via `SIBYL_OPENCLAW_CONFIG` (default `~/.openclaw/openclaw.json`).
  - Missing creds → poller skips delivery (no exception); `SendResult(ok=False, error="missing TELEGRAM_BOT_TOKEN"|"missing TELEGRAM_USER_ID")`.
- **`DEFAULT_EXPIRES_SECONDS = 300`** (5 min) per pending action, overridable per `request()` call; `expire_pending()` sweeps `pending` rows past `expires_at` to `expired`.
- **`DEFAULT_POLL_KINDS = ("HALT", "TRADE", "GATE", "PROMOTE", "DEPRECATE", "PR")`** — the poller's delivery filter (note: **does not include `ALERT`** by default).
- **`LONG_POLL_TIMEOUT_S = 25`** (`getUpdates` long-poll; matches Telegram's recommended max); `allowed_updates=["callback_query"]` to avoid the message firehose. Webhook is deliberately NOT used — GMK is Tailscale-only, so long-poll sidesteps tunnel/funnel routing.
- **Offset persistence**: last-seen update id in `data/chat_ops/telegram_offset.txt` (atomic tmp+rename). A crash mid-tick may re-process at most one update — safe because `confirm`/`deny` are "only-if-pending" atomic (`WHERE status='pending' AND expires_at > now()`); a stale/expired tap surfaces as a toast, not a double-action.
- **`set_telegram_message_id`** is idempotent (writes only when NULL) so an HTTP-success/DB-fail retry won't overwrite.
- **`record_auto_executed`** inserts directly as `consumed` with `expires_at=now()` so autonomous decisions show in the portal "Recent" list but are never delivered to Telegram and never block on approval (marker: `consumed_outcome.auto_executed`). Used by tournament auto-promote (Stage 3b) + supervisor retrainer deploy.
- **Fail-soft everywhere**: `event_hook`, the `ALERT` request path, the listener callback, and all Telegram HTTP calls swallow exceptions so a broken consumer / PG outage / Telegram error never breaks the SQL write path or the daemon loop.
- **`ChatActionsListener`** bounds connect + LISTEN at `_CONNECT_TIMEOUT_S = 10` / `_LISTEN_TIMEOUT_S = 10` (audit 2026-05-02 M10/W3) so a stuck PG instance can't freeze dashboard boot; reconnect backoff `DEFAULT_RECONNECT_BACKOFF_S = 1.0` → `MAX_RECONNECT_BACKOFF_S = 30.0`.
- **Theme default by severity**: `HALT` actions render with the `alert` theme (🚨, MarkdownV2-escaped, paged); everything else uses `bloomberg`. `compact` sends no `parse_mode` (Bot API rejects empty `parse_mode`).

## CLI

```bash
sibyl chatops poll              # single tick (deliver + 1 callback drain)
sibyl chatops poll --forever    # long-running systemd daemon
sibyl chatops resolve <id>      # CLI-side confirm/deny (cross-process; LISTEN/NOTIFY fans it out)
```

## See also

- CLAUDE.md Module Map → `src/sibyl/chat_ops/` row ("OpenClaw × Telegram approval substrate").
- `docs/KEY_CLASSES.md` — full class catalog (`ChatActions`, `ChatActionsListener`, `TelegramPoller`).
- Producers: `execution/trade_approval.py`, `trading/festina/gate_chat.py`, `research/tournament.py`, `risk/halt_consumer.py`, `monitoring/` `WebhookNotifier`.
- Portal surface: `/api/portal/chatops/*` + `chatops.html`.
