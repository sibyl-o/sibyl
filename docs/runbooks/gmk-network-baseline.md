# gmk network baseline — TO BE FILLED IN

Run `scripts/gmk_network_baseline.sh` on gmk as `sibyl`. The script
overwrites this file with the captured state — system services, network
managers, interfaces, tailscale state, sshd config, sway/wayland
entanglement, boot timing, failed units, errors, external drive
candidates, watchdog status.

Output of the script is the gate before any Phase 2 fix (NetworkManager
vs networkd path, tailscaled override, sshd_config drop-in, post-boot
probe) gets applied — Phase 2's branching depends on what's reported here.

After Phase 2 + Phase 5 land, re-run the script to confirm convergence:

```bash
bash scripts/gmk_network_baseline.sh
git diff docs/runbooks/gmk-network-baseline.md   # should show expected drift only
```
