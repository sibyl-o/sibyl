# sibyl-deadman — external dead-man's-switch (Cloudflare Worker)

The last hole from the 2026-07 liveness audit: every on-host pager (unit
sweeper, watchdogs, cron digest) shares gmk's failure domain — host death,
user-manager death, or tunnel death silences all of them at once. This
Worker probes `https://sibyl.oldham.io/health` from Cloudflare's edge every
5 minutes and posts to Slack when it goes dark (2 consecutive failures →
page within ~10 min; re-page every 30 min while down; one recovery notice).

| File | Purpose |
|------|---------|
| `src/index.js` | Probe + KV-backed failure state + Slack alert/recovery |
| `wrangler.toml` | Worker config: 5-min cron, `TARGET_URL` var, KV binding |

## Deploy (one-time, ~3 minutes, needs a browser for `wrangler login`)

```bash
cd deploy/cloudflare/deadman-worker
npx wrangler login                      # browser OAuth to the Cloudflare account
npx wrangler kv namespace create DEADMAN_KV
#   → paste the printed id into wrangler.toml [[kv_namespaces]] id=
npx wrangler secret put SLACK_WEBHOOK_URL   # paste the value from gmk /etc/sibyl/env
npx wrangler deploy
```

Verify: `curl https://sibyl-deadman.<account>.workers.dev/` returns the probe
state JSON (`"ok": true` after the first cron tick, ≤5 min). Fire drill:
`systemctl --user stop sibyl-dashboard` on gmk for ~12 min → expect the
Slack page; restart → expect the recovery notice.

## Notes

- **Failure domain**: runs on Cloudflare's edge — independent of gmk, its
  user manager, and cron. It shares fate only with the tunnel's edge side
  and Slack itself.
- **What a page means**: gmk down, cloudflared tunnel down, or the
  dashboard down. All three are page-worthy; triage order: dashboard unit →
  `cloudflared` service → host.
- **No repo secrets**: the Slack URL lives only as a Worker secret
  (`wrangler secret put`), same value as `SLACK_WEBHOOK_URL` in
  `/etc/sibyl/env` on gmk.
- Related: `docs/runbooks/external-uptime-monitoring.md` (the Cloudflare
  Healthcheck dashboard alternative — either works; this Worker version is
  scripted and free-plan-friendly).
