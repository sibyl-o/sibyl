# Cloudflare Access — Sibyl Ops Portal

Last reviewed: 2026-04-24 (Phase F)

This runbook describes how to put a zero-trust auth gate in front of
the public Cloudflare Tunnel at `sibyl.oldham.io`, plus how to expose
Grafana inside the same tunnel under `/grafana/` so the Bloomberg-
density ops portal can iframe `<iframe src="/grafana/d-solo/…">`
panels without a second hostname.

> **Audience:** the operator (single user). All steps are "do once,
> works forever" unless we add another identity.

---

## 1. Why Cloudflare Access?

The portal at `sibyl.oldham.io` already has fail-closed Bearer-token
auth (`SIBYL_DASHBOARD_TOKEN`) inside the FastAPI app. That's enough
for Tailscale-only access, but bearer tokens are awkward when the
operator is on a phone, on a hotel WiFi, or borrowing a laptop. We
want to "just open the URL and log in."

| Option | Pros | Cons |
|---|---|---|
| Tailscale only | Zero-trust, no public surface | Can't load the portal from a friend's phone |
| Bearer token in header | Works everywhere | Ugly; impossible from a browser without a custom extension |
| **Cloudflare Access** | OAuth/email PIN gate; nothing reaches the origin without auth | One-time setup, free tier covers 50 users |

Cloudflare Access is a zero-trust auth proxy. It sits **in front of**
the Cloudflare Tunnel and refuses to route any request that doesn't
carry a valid `CF_Authorization` JWT. Free tier: 50 seats — overkill
for a single operator.

The actual portal still runs on Tailscale internally. Cloudflare
Tunnel + Access is the public ingress; Tailscale is the bypass for
any time we want to debug behind the auth gate.

---

## 2. Step-by-step setup

All of this is one-time work in the Cloudflare dashboard.

### 2.1. Add an identity provider (email PIN)

1. Cloudflare dashboard → **Zero Trust** → **Settings** →
   **Authentication**
2. Under **Login methods**, click **Add new**
3. Choose **One-time PIN** — it's the simplest IdP, no Google OAuth
   integration required
4. Save. The provider is now globally available for Access apps.

> Optional upgrade later: add Google Workspace SSO if you want
> single-sign-on with `doldham@gmail.com`. Skip for v1.

### 2.2. Create the Access application

1. Zero Trust → **Access** → **Applications** → **Add an application**
2. Choose **Self-hosted**
3. Application configuration:
   - **Name:** `Sibyl Ops Portal`
   - **Session duration:** `24 hours`
   - **Application domain:** `sibyl.oldham.io`
4. **Identity providers:** check the One-time PIN provider you just
   created
5. **Application Appearance:** leave defaults (use the operator email
   as the displayed account).

### 2.3. Add the allow policy

Inside the application, **Add a policy**:

| Field | Value |
|---|---|
| Policy name | `Operator access` |
| Action | `Allow` |
| Session duration | `24 hours` (inherits from app) |
| Configure rules | **Include → Emails → `doldham@gmail.com`** |

Save. From this moment on, anyone hitting `https://sibyl.oldham.io`
gets a Cloudflare auth challenge → email PIN → 24-hour cookie.

### 2.4. Add a bypass policy for `/health`

Uptime probes (Cloudflare itself, or `curl` from another host) need
to hit `/health` without solving an auth challenge.

In the same application, **Add a policy**:

| Field | Value |
|---|---|
| Policy name | `Healthcheck bypass` |
| Action | **Bypass** |
| Path filter | `/health` |
| Configure rules | **Include → Everyone** |

> Cloudflare evaluates Bypass policies before Allow. The path filter
> ensures only `/health` is exempt; everything else still hits the
> Allow policy above.

### 2.5. Service token for headless API (optional)

If the operator runs a script outside Tailscale that talks to
`https://sibyl.oldham.io/api/...`, mint a service token:

1. Zero Trust → **Access** → **Service Auth** → **Create Service Token**
2. Name: `sibyl-ops-headless`
3. Save the `CF-Access-Client-Id` + `CF-Access-Client-Secret` to
   `~/.config/sibyl/cloudflare-svc-token` (or your password manager)
4. Add a new policy on the application:
   - Action: `Service Auth`
   - Rule: `Service Auth → Service Token = sibyl-ops-headless`

Use it from a script:

```bash
curl -H "CF-Access-Client-Id: $CF_ID" \
     -H "CF-Access-Client-Secret: $CF_SECRET" \
     https://sibyl.oldham.io/api/status
```

Skip this entirely if every script lives on Tailscale.

### 2.6. Test from an incognito window

```text
1. Open Chrome incognito → https://sibyl.oldham.io
2. Cloudflare PIN page appears
3. Enter doldham@gmail.com → receive PIN by email → enter PIN
4. Portal loads
5. Refresh / reopen — cookie persists for 24 h
```

If the portal does NOT load after auth, check the FastAPI logs —
Cloudflare's Access challenge happens before `SIBYL_DASHBOARD_TOKEN`
auth. Both need to be satisfied (Cloudflare Access at the edge, then
the bearer token in the FastAPI app — Cloudflare can inject it via
**Custom Headers**, or you can disable bearer auth and rely on Access
alone with `SIBYL_DASHBOARD_AUTH=off`).

> Recommendation: keep bearer auth ON, set `SIBYL_DASHBOARD_TOKEN`,
> and have Cloudflare Access add an `Authorization: Bearer <token>`
> header via **Application → Settings → HTTP Headers**. Defense in
> depth — if Access ever mis-routes, the FastAPI bearer check is the
> backstop.

---

## 3. cloudflared tunnel configuration

The tunnel binary on the GMK box already routes `sibyl.oldham.io` to
`localhost:8271`. The config lives at one of:

- `/etc/cloudflared/config.yml`
- `~/.cloudflared/config.yml`

### 3.1. Sub-path approach (RECOMMENDED — what Phase F uses)

**No tunnel changes needed.** Grafana is reverse-proxied by FastAPI
under `/grafana/` (see
`src/sibyl/monitoring/portal_grafana_proxy.py`). All traffic still
flows through the single `sibyl.oldham.io` tunnel.

Verify the tunnel still terminates correctly:

```bash
sudo cloudflared tunnel info <tunnel-name>
# → ingress should list sibyl.oldham.io → http://localhost:8271
```

### 3.2. Separate-tunnel approach (alternative — only if you don't
   want the FastAPI proxy)

If you'd rather give Grafana its own hostname `grafana.oldham.io`:

1. Edit `config.yml`:

   ```yaml
   tunnel: <tunnel-uuid>
   credentials-file: /etc/cloudflared/<tunnel-uuid>.json

   ingress:
     - hostname: sibyl.oldham.io
       service: http://localhost:8271
     - hostname: grafana.oldham.io
       service: http://localhost:3000
     - service: http_status:404
   ```

2. Add the DNS record:

   ```bash
   sudo cloudflared tunnel route dns <tunnel-name> grafana.oldham.io
   ```

3. Restart the daemon:

   ```bash
   sudo systemctl restart cloudflared
   ```

4. Add a SECOND Cloudflare Access application for
   `grafana.oldham.io` mirroring §2.2–§2.4. (Different cookies, same
   PIN provider.)
5. Update `GF_SERVER_ROOT_URL` in
   `deploy/docker-compose.observability.yml` to
   `https://grafana.oldham.io/` and remove `serve_from_sub_path`.

> **Recommendation:** use the sub-path approach. One hostname, one
> Access policy, one cookie, one set of CSP rules. The FastAPI proxy
> is ~200 LOC and already tested.

---

## 4. Slack / headless integrations

* **Slack app**: uses Socket Mode (outbound WebSocket from the GMK
  box to Slack). No public ingress, so nothing to configure here.
* **`/sibyl ask` deep-links**: if the Slack handler renders Grafana
  links, set:

   ```bash
   # sub-path approach (recommended)
   export SIBYL_GRAFANA_PUBLIC_URL=https://sibyl.oldham.io/grafana

   # separate-tunnel approach
   export SIBYL_GRAFANA_PUBLIC_URL=https://grafana.oldham.io
   ```

  Drop it into the dashboard service env file
  (`~/.config/systemd/user/sibyl-dashboard.service.d/env.conf`).

---

## 5. Verification checklist

Run all of these from a non-Tailscale device (phone on cellular, a
laptop on a coffee-shop WiFi, etc.).

- [ ] `curl https://sibyl.oldham.io/health` → `{"status":"ok"}` (no
  auth challenge — bypass policy active)
- [ ] `curl -i https://sibyl.oldham.io/` → `302` to
  `https://<team>.cloudflareaccess.com/...` (auth challenge)
- [ ] In a fresh incognito browser: `https://sibyl.oldham.io` →
  email PIN → portal loads, no console errors
- [ ] In the same window: `https://sibyl.oldham.io/grafana/` →
  Grafana home loads (sub-path approach)
- [ ] Open the portal's Bloomberg-density dashboard → embedded
  Grafana panels render without `Refused to display 'X' in a frame`
  CSP errors in the browser console
- [ ] Sign out / clear cookies → all of the above prompt for PIN
  again

---

## 6. Failure modes & gotchas

| Symptom | Likely cause | Fix |
|---|---|---|
| `Refused to display ... frame-ancestors` console error | CSP template missing | Verify `GF_SECURITY_CONTENT_SECURITY_POLICY_TEMPLATE` includes `https://sibyl.oldham.io` and restart Grafana |
| Grafana panels load but lose styling | `serve_from_sub_path` not set | Confirm `GF_SERVER_SERVE_FROM_SUB_PATH=true` and `GF_SERVER_ROOT_URL` ends with `/grafana/` |
| Infinite redirect loop on `/grafana` | Trailing slash mismatch | Send users to `/grafana/` not `/grafana`; FastAPI normally handles this with a 307 |
| Cloudflare auth never expires | Session duration not applied | Re-save the Access application; Cloudflare caches stale sessions |
| Bearer auth blocks portal even after Access success | Header injection misconfigured | Either set Cloudflare → Application → Settings → HTTP Headers to inject `Authorization: Bearer <token>`, or set `SIBYL_DASHBOARD_AUTH=off` and rely on Access alone |
| `502` from `/grafana/*` | Grafana container down | `docker compose -f deploy/docker-compose.observability.yml ps`, restart with `docker compose ... up -d grafana` |

---

## 7. Operator action items (do before flipping public)

1. **Apply Phase F config** — pull this branch, restart the
   Grafana stack:

   ```bash
   docker compose -f deploy/docker-compose.observability.yml up -d
   # → Grafana now listens at /grafana/ via the FastAPI proxy
   ```

2. **Wire the proxy into the FastAPI app** — the sibling agent owns
   `ops_dashboard.py`, but here's the one-line addition they need to
   make:

   ```python
   from sibyl.monitoring.portal_grafana_proxy import GrafanaProxyRouter

   app.include_router(GrafanaProxyRouter(), prefix="/grafana")
   ```

3. **Set up Cloudflare Access** per §2.

4. **Add the bearer token to Cloudflare's HTTP Headers** so the
   FastAPI bearer check stays a backstop:
   * Cloudflare → Access → Application → Settings → HTTP Headers
   * Header name: `Authorization`
   * Header value: `Bearer <SIBYL_DASHBOARD_TOKEN>`

5. **Run the verification checklist** in §5.

6. **Update `RUNBOOK.md`** with a one-liner pointing to this file.
