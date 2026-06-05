# chat_ops

Telegram-mediated operator approval substrate: a PostgreSQL-backed action queue plus a poll-and-deliver daemon that lets the operator approve/deny HALTs, trades, model promotions, and gate decisions from their phone. Producers (LiveTrader, KillSwitch wrapper, festina gate, etc.) enqueue `ChatAction` rows; the poller delivers them as inline-keyboard messages and writes the button result back to the row, closing the loop without OpenClaw or a CLI shellout.

## Components

| Module | Purpose |
|--------|---------|
| `actions.py` | `ChatActions` CRUD over the `chat_actions` table (migration 009) + `ChatAction` row dataclass. Defines `VALID_KINDS` (`HALT`/`GATE`/`TRADE`/`PROMOTE`/`DEPRECATE`/`ALERT`/`PR`), `VALID_STATUSES`, `TERMINAL_STATUSES`. `request`/`pending`/`confirm`/`deny`/`consumable`/`mark_consumed` drive the producer↔poller protocol. |
| `telegram_poller.py` | Long-lived consumer daemon (`sibyl chatops poll [--forever]`). Delivers undelivered pending rows, long-polls `getUpdates` for `callback_query` button presses, parses `<action_id>:<verb>`, calls `confirm`/`deny`, edits the message + `answerCallbackQuery`. Persists the update offset to `data/chat_ops/telegram_offset.txt`. |
| `telegram_sender.py` | Best-effort `sendMessage` sender with inline keyboards (Approve/Deny + per-kind variants). Theme-aware, never raises, returns `(ok, message_id)`. Token/chat default to `TELEGRAM_BOT_TOKEN` + `TELEGRAM_USER_ID`. |
| `notify_listener.py` | `ChatActionsListener` — daemon thread that `LISTEN`s on PG channel `chat_actions_changed` (migration 010 trigger) and forwards each change to an in-process callback so dashboard browser tabs see Telegram/CLI approvals in real time. Reconnects with capped backoff; fail-soft if PG is down. |
| `themes.py` | Named, IO-free message themes (`bloomberg`/`alert`/`digest`/`compact`) — emoji palette, parse mode, header/bullet/pill decorators that any output path can render through. |
| `chat_bg.py` | Composes Telegram `tg://bg` / `tg://addtheme` deep-links (with `https://t.me/...` mirrors) so the operator can one-tap-apply a curated Sibyl wallpaper/chat theme. |

## Notes

- The poller uses long-poll (not a webhook) because GMK is Tailscale-only — exposing a webhook would need Cloudflare Tunnel or Tailscale Funnel.
- Telegram delivery is at-least-once; `confirm`/`deny` are "only-if-pending" guarded so a re-processed update is idempotent.
- The poller runs as its own systemd daemon, NOT through OpenClaw — see the `__init__.py` entrypoint note.
