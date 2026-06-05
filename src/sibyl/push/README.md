# Push

APNs push notifications for the `sibyl-ios` companion app. Delivers kill-switch trip alerts (live, daemon-driven) and a daily P&L digest (timer-driven) to registered iOS devices. Built on the existing `httpx[http2]` + `cryptography` stack — no extra dependencies.

## Components

| Module | Purpose |
|--------|---------|
| `apns_client.py` | `ApnsClient` — token-based APNs sender (JWT ES256 over HTTP/2). Signs a provider token with the `.p8` key, `send`/`send_to_all` over a shared HTTP/2 connection, returns `ApnsResult` (`ok`, `unregistered` for 410/BadDeviceToken). |
| `device_store.py` | `DeviceStore` — wrapper over the `device_tokens` table (migration 024): `register` (upsert+reactivate), `active_tokens`, `deactivate`. |
| `apns_notifier.py` | `ApnsNotifier` — `LISTEN sibyl_kill_switch` → push daemon. On each `trip` event, looks up strategy/reason from `sibyl_events` and fans an alert to all active tokens, pruning dead ones. CLI entrypoint with `--test`. |
| `pnl_digest.py` | Timer-driven daily P&L summary push. Reads paper-book states via the dashboard's `read_paper_states`, builds an aggregate NAV/P&L message, and pushes through `ApnsNotifier`. |

## Notes

- Config via env: `SIBYL_APNS_KEY_PATH`, `SIBYL_APNS_KEY_ID`, `SIBYL_APNS_TEAM_ID`, `SIBYL_APNS_BUNDLE_ID`, `SIBYL_APNS_ENV` (production/sandbox).
- iOS app registers tokens via `POST /api/portal/devices`.
- systemd units: `sibyl-apns-notifier.service` (always-on) and `sibyl-pnl-digest.timer` (daily oneshot).
- Notifier auto-reconnects with exponential backoff; missing `psycopg2` disables it gracefully.
