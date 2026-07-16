# External uptime monitoring

> **Why this exists.** All Sibyl probes today run on the gmk host itself.
> If gmk kernel-panics at 04:00 UTC or the Cloudflare tunnel drops, no
> probe can fire and the operator has no way to know until they next
> open the dashboard. The 2026-05-13 multi-domain outage was discovered
> manually at 09:17 UTC. v1.0 needs an external watcher.

> **2026-07-16 status + scripted alternative.** The 2026-07 liveness audit
> found NO live evidence this Healthcheck was ever configured (the journal
> showed only local `/health` hits, no 60s multi-region pattern), and the
> Uptime Kuma container was not running. A scripted, repo-tracked
> alternative now exists: **`deploy/cloudflare/deadman-worker/`** — a
> Cloudflare Worker on a 5-min cron that probes the same endpoint and posts
> to Slack (2-failure threshold, 30-min re-page, recovery notice). One-time
> deploy needs `wrangler login`; see its README. Either this Worker or the
> dashboard Healthcheck below satisfies the requirement — pick one and
> fire-drill it.

## What it is

A Cloudflare Healthcheck that pings the public-facing `/health` endpoint
every 60s and alerts via the existing webhook + Telegram channel after
3 consecutive failures.

The endpoint already exists (no code change required):

- `src/sibyl/monitoring/ops_dashboard.py:2166` — `@app.get("/health")`
- `src/sibyl/monitoring/ops_dashboard.py:1972` — `_AUTH_EXEMPT_PATHS` includes `/health`
- `tests/integration/dashboard/test_health_endpoint_public.py` — CI test that
  asserts the no-auth promise

## Operator setup (one-time)

1. Cloudflare dashboard → select the `oldham.io` zone → **Health Checks** in the left nav.
2. **Create Health Check**:
   - Name: `sibyl-dashboard`
   - Hostname / URL: `https://sibyl.oldham.io/health`
   - Type: `HTTPS`
   - Path: `/health`
   - Method: `GET`
   - Expected codes: `200`
   - Expected response body (optional but recommended): `status` (substring match)
   - Check regions: pick 2-3 geographically diverse (e.g. WNAM, EEU, APAC)
   - Interval: `60` seconds
   - Retries: `2`
   - Timeout: `5` seconds
   - Consecutive fails to trigger DOWN: `3`
   - Consecutive successes to trigger UP: `2`
3. **Notifications**:
   - Add the existing operator webhook destination (same webhook the
     paper traders use for halt alerts).
   - Add Telegram if you want phone-pop on outage.

## What it catches

- `gmk` kernel-panicked, rebooted, or off the network.
- `sibyl-dashboard.service` failed and didn't auto-restart.
- Cloudflare tunnel (cloudflared) dropped and the public hostname is
  unreachable.
- `nginx` / TLS termination broke (less likely — Cloudflare handles TLS).

## What it does NOT catch

Anything where the dashboard process is responsive but some downstream
component is degraded:

- A paper trader halt (use the existing kill-switch webhook).
- Stale heartbeats (use `/api/data-freshness` + existing alerts).
- LLM budget exhaustion (A8 panel + alert covers this).
- Reconciliation drift (A3 escalation covers this).

`/health` is intentionally a **liveness** probe, not a **readiness**
probe. It returns 200 whenever the dashboard process is alive enough
to serve a route. Other endpoints (`/api/portal/domain-health`,
`/api/portal/listener-health`) are the readiness signals.

## Verifying the setup

From a host outside gmk's network (e.g. phone hotspot):

```bash
curl -fsS -w "HTTP %{http_code} in %{time_total}s\n" https://sibyl.oldham.io/health
```

Expected: `{"status":"ok"}HTTP 200 in <0.5s`.

To simulate a failure:

```bash
# On gmk
systemctl --user stop sibyl-dashboard.service
```

Within 3 minutes Cloudflare should fire the DOWN notification. Restart
the dashboard:

```bash
systemctl --user start sibyl-dashboard.service
```

Within 2 minutes Cloudflare should fire the UP notification (clears).

## Why `/health`, not `/api/health`

The original A2 plan proposed adding a new `/api/health` route. After
reviewing `ops_dashboard.py:2166`, `/health` already exists and is already
in `_AUTH_EXEMPT_PATHS` and `_CSRF_EXEMPT_PATHS`. No code change needed.
Reuse beats addition.

## Related

- `docs/adr/006-v1.0-ga-readiness.md` (C-criteria; external observability)
- `docs/postmortems/2026-05-13-multi-domain-outage.md` (the outage this
  prevents recurring undetected)
- `tests/integration/dashboard/test_health_endpoint_public.py` (CI guard)
