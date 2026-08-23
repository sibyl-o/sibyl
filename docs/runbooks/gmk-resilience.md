# gmk Resilience Runbook

This runbook indexes the system-level resilience layers installed on the
gmk box and how to verify each one is operational. Each layer was
introduced by a specific PR; see `git log` for the rationale.

## Layer overview

| Layer | What | Trigger | Installed by |
|---|---|---|---|
| Hardware watchdog | Intel iTCO reboots box on userspace hang | 30s of missed pings | PR #?? — `deploy/scripts/install_watchdog.sh` |
| SMART monitoring | Predict NVMe failure (wear, sector errors) | Threshold breach | PR #?? — `deploy/scripts/install_smartd.sh` |
| systemd-oomd | Userspace OOM killer (PSI-aware) | 60% mem pressure for 20s | PR #?? — `deploy/scripts/install_systemd_oomd.sh` |
| Apt reboot schedule | Saturday-only auto-reboot for kernel patches | Sat 04:00 UTC | PR #48 — `scripts/install_apt_reboot_policy.sh` |
| Service hardening | Wants=network-online, Restart=always | Service exit | PR #48 — `deploy/systemd-user/sibyl-paper-*.service` |
| Contract fast-retry | Scanner re-polls 60s on empty | Empty contract list | PR #48 — `live_trader.py:_contract_refresh_loop` |
| Claude API fallback | Ollama fallback + 24h circuit breaker | claude --print fails | PRs #51/#52 — `scripts/claude_invoke.py` |

## Daily verification (operator)

```bash
ssh gmk '
echo "--- Disk ---"           ; df -h /
echo "--- Watchdog ---"       ; cat /sys/class/watchdog/watchdog0/state 2>/dev/null || echo "not active"
echo "--- smartd ---"         ; systemctl is-active smartd
echo "--- oomd ---"           ; systemctl is-active systemd-oomd
echo "--- ollama (fallback)" ; systemctl is-active ollama && curl -sf -m 2 http://127.0.0.1:11434/api/tags | head -c 100
echo "--- paper services ---" ; systemctl --user list-units "sibyl-paper-*" --state=active --no-legend | wc -l
echo "--- recent SMART alerts ---" ; journalctl -t sibyl-smart-alert --since "7 days ago" | tail -5
echo "--- recent OOM kills ---" ; journalctl -u systemd-oomd --since "7 days ago" | grep -i killed | tail -5
'
```

## What each layer does NOT cover

- **Power outage > UPS battery**: covered by `nut-client` graceful shutdown (Tier 5 of the resilience plan). Without nut, an ungraceful poweroff still risks Postgres WAL replay on next boot.
- **Network partition (Tailscale down)**: paper services keep cycling locally but can't reach Kalshi. Recovery automatic when network returns. There's no in-box "park trades" mode for prolonged outages — covered by daily reconciliation.
- **TrueNAS unavailable during backup window**: borg backup fails for one night; next night retries. Add a `borg list` check + webhook alert if you want explicit notification (Tier 4 follow-on).
- **Anthropic billing leak (claude routed to API not session)**: caught by `claude_print_invoker.claude_subprocess_env()` stripping `ANTHROPIC_API_KEY` (PR #51) and the circuit breaker opening after 5 failures.

## Incident response cheatsheet

| Symptom | First check | Then |
|---|---|---|
| Paper trader showing "0 contracts polled" >2h | `systemctl --user status sibyl-paper-<domain>` for restart loops, `dig kalshi.com @127.0.0.1` for DNS | If DNS slow on cold boot, unbound (Tier 3) not yet installed |
| SMART warning posted to dashboard | `sudo smartctl -a /dev/nvme0n1` for full attribute dump | If Percentage_Used > 80% or Available_Spare < 10%, plan replacement |
| OOM kill in journal | `journalctl -u systemd-oomd -S "1 hour ago"` for which cgroup was killed | If Postgres or non-paper service was killed, raise paper services' ManagedOOMMemoryPressure to 'avoid' |
| Box auto-rebooted unexpectedly | `last reboot` for time; `journalctl -k --since "30 min ago"` for kernel logs | If repeated, check watchdog 30s window — might be too tight under sustained heavy GPU work |
| `/` filling up again | `sudo du -hx -d 2 / \| sort -rh \| head -10` | Common culprits: `/opt/docker.OLD` re-creation, journald cap blown, Ollama models re-pulled to /usr/share |

## Tailscale + unbound caveat

`deploy/scripts/install_unbound.sh` (Tier 3) auto-skips on this host
because Tailscale's MagicDNS rewrites `/etc/resolv.conf` to point at
`100.100.100.100`. Standard local-resolver installs are a no-op under
that setup.

To enable unbound under Tailscale anyway (do NOT do this casually —
the cold-boot DNS race the script targeted is likely already fixed by
PR #48's `Wants=network-online.target`, which prevents paper services
from starting before Tailscale comes up):

1. Pick one approach:
   - **Tailscale admin console**: DNS → Use custom nameservers → add
     `127.0.0.1`. Applies tailnet-wide. Tailscale forwards `*.ts.net`
     internally; unbound handles everything else.
   - **Per-node**: `sudo tailscale set --accept-dns=false` then manage
     /etc/resolv.conf manually. Loses *.ts.net resolution **unless**
     you add `forward-zone: name: "ts.net" forward-addr: 100.100.100.100`
     to the unbound config first.

2. Re-run the installer with `--force-on-tailscale` (not currently
   implemented — would need a follow-up PR if this ever becomes
   actually-needed).

## SSH-survives-reboot procedure (post-2026-05-24)

After the production-bullet-proofing pass, the canonical safe-reboot recipe
over SSH is:

```bash
# Schedule reboot for +20 minutes; if SSH wedges mid-cutover the box
# still reboots cleanly. Cancel any time within the window.
# sibyl: no-exit-contract (scheduled reboot, not a detector)
sudo systemd-run --on-active=20min --unit=sibyl-test-reboot.service \
    /sbin/shutdown -r now "scheduled SSH-survives-reboot"

# Confirm:
systemctl list-timers sibyl-test-reboot.timer

# Cancel during the 20-min window:
sudo systemctl stop sibyl-test-reboot.timer sibyl-test-reboot.service
sudo shutdown -c
```

Post-reboot, from your laptop within ~90 seconds:

```bash
ssh sibyl@192.168.1.5 'systemctl is-system-running; cat data/post_boot_sanity.json | jq .overall'
ssh sibyl@<tailscale-name> 'tailscale status --self'
```

Both should return; `post_boot_sanity.json.overall` should be `"PASS"`. If
either probe fails, the `sibyl-network-postboot.service` JSON
(`data/network_postboot.json`) tells you which layer broke (routable IPv4
/ tailscale / sshd). Roll back the network-postboot probe via
`sudo systemctl mask sibyl-network-postboot.service` if it's the regression
— the box still comes up, the JSON just stops updating.

## Backup layers (post-2026-05-24; off-site added 2026-07-12)

Full 3-2-1 (off-site LIVE and drill-proven since 2026-07-12, #1324–#1326;
independent from-Mac recovery re-proven 2026-07-14 — one Bitwarden passphrase
decrypts all three repokey repos, no keyfile needed):

| Layer | Repo | Unit | When |
|---|---|---|---|
| TrueNAS (primary) | `ssh://borgwarehouse@truenas-scale/./<id>` | `sibyl-borg-backup.service` | Daily 03:30 local ± 5m |
| External USB | `/mnt/sibyl-external/borg-repo` | `sibyl-borg-backup-external.service` | Daily 04:30 local ± 5m |
| Off-site (BorgBase) | BorgBase repo (per-repo key grant) | `sibyl-borg-backup-offsite.service` | Daily |
| Drill (TrueNAS) | — | `sibyl-borg-restore-drill.service` | 2nd Sunday/month 04:00 UTC |
| Drill (external) | — | `sibyl-borg-restore-drill-external.service` | 3rd Sunday/month 04:00 UTC |
| Drill (off-site) | — | `sibyl-borg-restore-drill-offsite.service` | Monthly |

External-drive layer skips cleanly (ConditionPathIsMountPoint) when the
drive is unplugged; the TrueNAS layer keeps running. Re-plug the drive and
the next 04:30 fire writes the missed snapshot.

## Out of scope here

- ~~Off-site cloud backup~~ — SHIPPED 2026-07-12 (BorgBase, see table above; drills false-PASS-hardened in #1321).
- UPS (Tier 5) — see `docs/runbooks/ups-graceful-shutdown.md` once shipped.
- Monitoring dashboard (Tier 6) — see `dashboards/grafana/gmk-host.json`.
