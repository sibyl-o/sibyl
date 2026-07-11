# Ops-dashboard Cloudflare edge caching (under Access)

**Audience:** operator applying Cloudflare dashboard config for `sibyl.oldham.io`.
**Context:** the ops dashboard is served from the gmk NUC via a **cloudflared named
tunnel**, fronted by **Cloudflare Access (Zero Trust)**. Origin cache headers are
already correct (immutable `?v=<sha256>` static assets; `no-cache` shell/pages;
gzip/brotli). See the 2026-07-11 perf investigation.

## Why edge caching is worth doing (and what it will NOT fix)

Measured end-to-end over the tunnel: a cold `/api/portal/live` page-load is ~2.5s
= **~1s origin (already cut from 7s by the app-side cache) + ~1.5s Access/tunnel
RTT**. The remaining ~1.5s is the network path to a home NUC through Access.

- **Edge-caching the static assets** removes their round-trip to gmk for cold
  loads, second operators, mobile, and any cache-cleared browser. This is the
  real win here.
- **It will NOT speed up the API `/api/*` responses** — those are per-user,
  auth-gated, and change constantly; they must not be edge-cached. API latency is
  already handled app-side (`SingleFlightTTL`).

**Default behaviour today:** a hostname behind Access is `cf-cache-status: BYPASS`
— Cloudflare will not cache anything, including the immutable `/static/` assets.
The steps below carve `/static/` out of that default.

## Step 1 — Access **bypass** policy for the asset path (Zero Trust dashboard)

The static assets are already app-auth-exempt (they carry no data and are
content-hash fingerprinted), so they do not need the Access JWT hop.

Zero Trust → Access → Applications → the `sibyl.oldham.io` app → Policies:
- Add a policy **Action: Bypass**, **Include: everyone**, scoped by path to
  `/static/*` (use an Application path or a dedicated app for the path if your
  plan requires path-scoped policies).
- Leave every other path (the shell, `/api/*`, `/pages/*`) behind the existing
  Allow policy — those still require Access.

This lets Cloudflare serve `/static/*` without an Access challenge, which is the
precondition for edge caching them.

## Step 2 — Cache Rule: make `/static/*` edge-cacheable (main dashboard)

Rules → Cache Rules → Create:
- **When incoming requests match:** `URI Path` `starts with` `/static/`
- **Then:**
  - Cache eligibility: **Eligible for cache**
  - Edge TTL: **Respect origin** (the origin already sends
    `Cache-Control: public, max-age=31536000, immutable`), or set **Edge TTL =
    1 year** explicitly.
  - Browser TTL: Respect origin.
- The origin already appends `?v=<sha256>` to every asset URL and CF's default
  cache key includes the query string, so a changed asset gets a new URL → clean
  cache bust. **No manual purge needed on deploy.**

Verify: `curl -I https://sibyl.oldham.io/static/portal/js/portal.js?v=<hash>` →
expect `cf-cache-status: HIT` (after the first request warms it).

## Step 3 — Free global toggles (no code, low risk)

Speed → Optimization / Caching:
- **Tiered Cache → Smart Tiering: ON** — with a single home origin, this
  coalesces cross-PoP misses into one tunnel fetch (an upper-tier PoP holds the
  copy). Pure win, no downside.
- **Brotli: ON**, **HTTP/3 (with QUIC): ON**, **0-RTT: ON** — small connection
  and text-compression wins on the cached asset path.

## Do NOT do

- **Do not edge-cache `/api/*`.** They are per-user, auth-gated, and mutate.
  A CF Worker micro-cache of API JSON would duplicate the app-side
  `SingleFlightTTL` and, without a strict read-only-GET allowlist, risks
  edge-caching a `halt`/`clear-killswitch`/chatops action. Not worth it.
- **Do not** enable "Cache Everything" at the zone level — it would sweep the
  shell + `/api/*` into the edge cache.
- **Skip Argo Smart Routing** (paid) — the cloudflared named tunnel already rides
  CF's backbone, and Tiered Cache captures the single-origin benefit for free.

## Expected result

Cold/second-device asset loads serve from the nearest CF PoP instead of the NUC.
The API-TTFB path is untouched (handled app-side). If, after this, the ~1.5s
Access/tunnel RTT on API calls is still the felt bottleneck, the remaining levers
are app-side (longer composite TTL / client `_FETCH_TTL_MS`) — not Cloudflare.
