# Slack Ops App First-Run Setup

Phase C of the Sibyl Ops Console plan ships a Slack bot that runs in
**Socket Mode** — it opens an outbound WebSocket to Slack, so no
public URL or webhook ingress is required. The single-host deployment
just needs the bot running as a systemd service alongside the dashboard.

## Prerequisites

- A Slack workspace where you can install custom apps.
- The `sibyl[ops]` extra installed (adds `slack_bolt[async]`):
  ```
  uv pip install -e '.[ops]'
  ```
- Decide on three Slack channel IDs (right-click channel → Copy → Copy link;
  the trailing path segment is the ID, looks like `C0123456789`):
  - `#sibyl-pages`   — `SLACK_CHANNEL_PAGES` (critical alerts, @-mentions you)
  - `#sibyl-ops`     — `SLACK_CHANNEL_OPS` (warnings, halt/resume broadcasts)
  - `#sibyl-digest`  — `SLACK_CHANNEL_DIGEST` (info-level rollups)
- Your Slack user ID for `@`-mentions (Slack profile → ⋯ → "Copy member ID",
  starts with `U...`). Used for `OPERATOR_USER_ID`.

## 1. Create the app from the manifest

Go to <https://api.slack.com/apps> → **Create New App** → **From an app
manifest** → paste:

```yaml
display_information:
  name: Sibyl Ops
  description: Trading operator console
  background_color: "#0b1b2b"
features:
  bot_user:
    display_name: sibyl
    always_online: true
  slash_commands:
    - command: /sibyl
      description: Sibyl trading control
      usage_hint: "status | halt <strategy> | resume <strategy> | approve <rec_id> | reject <rec_id> | dashboard <name> | ask <question>"
      should_escape: false
oauth_config:
  scopes:
    bot:
      - commands
      - chat:write
      - chat:write.public
      - links:write
      - views:write
settings:
  interactivity:
    is_enabled: true
  socket_mode_enabled: true
  org_deploy_enabled: false
  token_rotation_enabled: false
```

Click through to install. Slack will mint:

- `Bot User OAuth Token` (`xoxb-...`) under **OAuth & Permissions**
- `App-Level Token` with scope `connections:write` under **Basic Information →
  App-Level Tokens** (`xapp-...`) — create one explicitly if missing
- `Signing Secret` under **Basic Information**

## 2. Wire up the env file

`/etc/sibyl/env` (referenced by `deploy/systemd/sibyl-slack-app.service`):

```sh
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
SLACK_SIGNING_SECRET=...

SLACK_CHANNEL_PAGES=C0123456789
SLACK_CHANNEL_OPS=C0123456789
SLACK_CHANNEL_DIGEST=C0123456789
OPERATOR_USER_ID=U0123456789

# Optional overrides — defaults shown.
SIBYL_DASHBOARD_URL=http://localhost:8271
SIBYL_GRAFANA_URL=https://grafana.sibyl.local
```

`chmod 600 /etc/sibyl/env && chown sibyl:sibyl /etc/sibyl/env`.

## 3. Install the systemd unit

```sh
sudo cp deploy/systemd/sibyl-slack-app.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sibyl-slack-app.service
sudo journalctl -u sibyl-slack-app -f
```

Look for `sibyl-slack-app starting; dashboard=...` followed by
`SocketModeHandler started`. If you see `missing required env vars`,
the env file is wrong — re-check step 2.

## 4. Smoke test

In any channel where you've invited the bot:

- `/sibyl status` — should reply with NAV, Day PnL, gross expo, open recs,
  kill-switch status, and an "Open Live Ops" button.
- `/sibyl dashboard live` — should reply with a Grafana deep link.
- `/sibyl dashboard injection` — should be rejected (allowlist check).
- `/sibyl halt momo_v3` — pops the confirmation modal; clicking **Confirm**
  trips the per-strategy kill switch and broadcasts to `#sibyl-ops`.

## 5. Verify the audit trail

Every actuating slash command writes a row to `data/audit_trail.jsonl`:

```json
{"event_type":"operator_override","actor":"U0123456789","action":"halt",
 "target":"momo_v3","source":"slack","ts":"2026-04-25T...","request_id":"..."}
```

Tail it during testing: `tail -f data/audit_trail.jsonl | jq .`.

## Rollback

`sudo systemctl disable --now sibyl-slack-app.service`. The bot does not
hold any database connections; stopping it is safe.
