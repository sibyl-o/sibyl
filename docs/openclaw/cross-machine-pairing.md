# Cross-machine pairing — Mac ↔ NucBox via OpenClaw

Status: NucBox-side ready as of 2026-05-03. Mac-side steps still need a
human at the Mac to execute.

OpenClaw supports pairing multiple devices to a single gateway. The
NucBox already runs the gateway; pairing the Mac to it lets you issue
`sibyl status equity`, `sibyl chatops list`, etc. from the Mac terminal
and have them execute against NucBox state — replacing the repetitive
`ssh gmk + cd + uv run sibyl …` dance.

## NucBox-side state (already done)

| Item | Value | Where |
|---|---|---|
| Gateway service | `openclaw-gateway.service` (user mode) | `~/.config/systemd/user/` |
| Bind | `loopback` (127.0.0.1:18789) | `gateway.bind` |
| Tailscale exposure | `serve` mode | `gateway.tailscale.mode` |
| Tailnet URL | `https://gmk.pug-nessie.ts.net/` | `tailscale serve status` |
| Auth | bearer token in `~/.openclaw/openclaw.json` (`gateway.auth.token`) | `/home/sibyl/.openclaw/openclaw.json` |
| Telegram bot | `@sibyl_gmk_bot` (paired, locked to user 5528870359) | `channels.telegram.allowFrom` |
| Healthcheck | `openclaw-healthcheck.timer` every 2min, alerts via Telegram | `~/.config/systemd/user/` |

The gateway is **only** reachable on:
1. NucBox loopback (`http://127.0.0.1:18789`)
2. Anything on the same tailnet (`https://gmk.pug-nessie.ts.net/`)

It is NOT exposed on the LAN, public internet, or via tailscale Funnel.

## Mac-side setup (one-time, run on richs-mba)

```bash
# 1. Install OpenClaw (Node 20+ required — already on Mac via brew/nvm)
npm i -g openclaw

# 2. Pair to the NucBox gateway
openclaw devices pair --gateway wss://gmk.pug-nessie.ts.net/

# This prints a pairing code. Copy it.
```

Then on the NucBox approve the pairing:

```bash
ssh gmk
openclaw pairing approve devices <CODE>
```

Verify on Mac:

```bash
openclaw devices list   # should show the new Mac entry
```

## Daily use (on Mac)

```bash
openclaw run "sibyl status equity"
openclaw run "sibyl chatops list --kind HALT"
openclaw run "sibyl research queue stats"
openclaw run "systemctl --user status sibyl-dashboard"
```

The CLI executes on NucBox where the data lives. Your Mac doesn't need
the Sibyl repo, the Python venv, or any database access — it's a thin
client over WSS.

## Trust model

- The Mac is a fully-trusted device (same as a stored SSH key). If the
  Mac is compromised, Sibyl prod is compromised regardless.
- Pairing tokens persist in `~/.openclaw/devices/`. Revoke from NucBox
  with `openclaw devices revoke <id>` if the Mac is lost.
- All commands still go through Sibyl's existing risk gates — a Mac
  user typing `sibyl risk halt "..."` triggers the same Telegram-confirm
  flow as direct NucBox access. The Mac doesn't bypass anything.

## Troubleshooting

**`wss://gmk.pug-nessie.ts.net/` times out from the Mac:**
- Check Mac is on tailnet: `tailscale status | grep -i mac`
- Check NucBox tailscale serve is up: `ssh gmk tailscale serve status`
- Check gateway is alive: `ssh gmk systemctl --user status openclaw-gateway`

**`openclaw pairing approve devices` rejects the code:**
- Codes expire after a few minutes — re-run `openclaw devices pair`
- Confirm both sides see the same gateway URL

**Sibyl CLI commands fail with auth errors but pairing succeeded:**
- The pairing handshake gives the Mac a device-scoped token, not the
  gateway bearer token. The Mac should never see the gateway token in
  `gateway.auth.token`.

## When to use this vs `ssh gmk`

| Use OpenClaw pairing for | Use `ssh gmk` for |
|---|---|
| One-shot Sibyl CLI queries | Editing `/etc/sibyl/env` |
| Status / monitoring lookups | Crontab management |
| Triggering halt/promote/deprecate flows | sudo operations |
| Avoiding the cd-uv-run prefix dance | Real shell debugging |

OpenClaw pairing is a quality-of-life improvement, not an SSH replacement.
