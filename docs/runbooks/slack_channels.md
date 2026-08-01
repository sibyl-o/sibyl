# Slack channel topology + routing

Three channels, mapped onto the two delivery stacks (severity-routed webhook
stream in `webhooks.py`; interactive incident projection in `incident_slack.py`).
The mention machinery already exists in code — this runbook is the wiring.

## Topology

| Channel | Vis | Env var(s) | What lands there |
|---|---|---|---|
| `#sibyl-alerts` | public | `SLACK_CHANNEL_PAGES` + `SLACK_CHANNEL_OPS` | The severity stream. **critical** posts prepend `<@OPERATOR_USER_ID>` (a real page — set Slack notifications for mentions); **warning** flows unmentioned. One channel for both keeps the pager distinction where it belongs: the mention, not the channel. |
| `#sibyl-respond` | **private** | `SLACK_CHANNEL_INCIDENTS` | The workbench: incident notices with ack/snooze/resolve/pin buttons, escalations, the 9am ET digest. Private is deliberate — the buttons *actuate* (resolve closes GitHub issues); only the operator should see or press them. The OpenClaw Claude advisor belongs here too, next to the buttons it advises on. |
| `#sibyl-tickets` | public | `SLACK_CHANNEL_DIGEST` + the GitHub app | The paper trail: GitHub issue opened/closed events (`/github subscribe sibyl-o/sibyl issues`) and the info-severity stream (recoveries, system notices). A ledger, not a pager — mute it freely. |

## Operator setup (one-time)

1. Slack member ID: profile → ⋯ → "Copy member ID" → `/etc/sibyl/env`
   `OPERATOR_USER_ID=U…`. (Or discover via the bot: `users.list`, pick the
   non-bot user.)
2. Channel IDs (right-click channel → copy link; the `C…` tail):
   `SLACK_CHANNEL_PAGES=C…alerts`, `SLACK_CHANNEL_OPS=C…alerts`,
   `SLACK_CHANNEL_INCIDENTS=C…respond`, `SLACK_CHANNEL_DIGEST=C…tickets`.
3. Invite the Sibyl bot to all three channels (`/invite @sibyl`); the private
   `#sibyl-respond` requires an explicit invite.
4. `/github subscribe sibyl-o/sibyl issues` in `#sibyl-tickets`.
5. Restart the alert daemons + `sibyl-slack-app.service` so every
   `WebhookNotifier.from_env()` picks up the routing.
6. Verify: fire a test critical (`notify_sync` smoke or wait for the next real
   one) → `#sibyl-alerts` post carries the `<@…>` mention; check the 9am digest
   lands in `#sibyl-respond`.

## Failure semantics worth knowing

- Any `SLACK_CHANNEL_*` unset → that severity falls back to the legacy
  `SIBYL_WEBHOOK_URLS` single-URL path (delivery without mention). That was the
  pre-2026-07-30 state: critical had the same delivery guarantees as info.
- `SLACK_CHANNEL_INCIDENTS` deliberately has **no fallback** — incident notices
  either reach the workbench or are logged as undelivered, never sprayed to a
  general channel (`incident_slack.py`).
