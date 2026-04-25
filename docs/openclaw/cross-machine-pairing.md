# Cross-machine pairing — Mac ↔ NucBox via OpenClaw

Status: setup notes (Phase C1 of the OpenClaw × Sibyl integration plan).

OpenClaw supports pairing multiple devices to a single gateway. The
NucBox already runs the gateway; pairing the Mac to it lets you issue
`sibyl status equity`, `sibyl chatops list`, etc. from your Mac terminal
and have them execute against the NucBox state — replacing the
repetitive `ssh gmk + cd + uv run sibyl …` dance.

## What's already in place

- NucBox runs `openclaw-gateway.service` on port 18789 (loopback).
- Telegram bot (@sibyl_gmk_bot) is paired and locked to your user id.
- chat_actions table + 5 producers/consumers (HALT/GATE/TRADE/PROMOTE)
  all live on NucBox.

## Adding the Mac as a paired device

The Mac will be a *thin client* — it issues commands that route to the
NucBox gateway. We do NOT pair the Mac as a separate gateway because
there's only one Sibyl repo state worth talking to (NucBox's).

### One-time setup

1. **Install OpenClaw on Mac**:
   ```bash
   brew install --cask orbstack    # already done
   npm i -g @anthropic-ai/claude-code openclaw
   ```

2. **Pair Mac → NucBox gateway**:
   ```bash
   # On Mac:
   openclaw devices pair --gateway ws://gmk:18789
   # OpenClaw prints a pairing code. Run on NucBox to approve:
   ssh gmk
   openclaw pairing approve devices <CODE>
   ```

3. **Verify**:
   ```bash
   # On Mac:
   openclaw devices list   # should show the new Mac entry
   ```

### Daily use

Once paired, ad-hoc Sibyl commands routed via OpenClaw run on NucBox:
```bash
# On Mac:
openclaw run "sibyl status equity"
openclaw run "sibyl chatops list --kind HALT"
openclaw run "sibyl research queue stats"
```

OpenClaw piles up a thin layer of authentication + transport but the
side-effect (the Sibyl CLI run) happens on NucBox where the data lives.

### Trust model

- Mac is treated as a fully-trusted device (same as a stored SSH key).
  If the Mac is compromised, prod is compromised regardless.
- Pairing tokens persist in `~/.openclaw/devices/`. Revoke from NucBox
  with `openclaw devices revoke <id>` if you ever need to cut access.
- All commands still go through Sibyl's existing risk gates — a Mac
  user with `sibyl risk halt "..."` triggers the same Telegram-confirmation
  flow as direct NucBox access. The Mac doesn't bypass anything.

## Why ssh-based access is still fine

Pairing is a quality-of-life improvement, not a replacement. Direct
`ssh gmk` access continues to work — and remains the right tool for:
- editing config files (`/etc/sibyl/env`, `/etc/sibyl/deploy.conf`)
- crontab management
- sudo operations
- debugging anything where you need a real shell

The OpenClaw-paired path is best for:
- one-shot status queries
- triggering single CLI commands
- avoiding the cd-uv-run prefix dance

## Open follow-ups

- Pre-bake a Mac launchd LaunchAgent so the pairing token refreshes
  automatically (currently expires per OpenClaw's default).
- Consider exposing a Raycast / Alfred snippet for the most common
  status queries.
