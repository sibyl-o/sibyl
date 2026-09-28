Check or control one paper book on gmk. Every paper book runs there under systemd, never on this Mac.

Usage: `/paper status [book]` | `/paper start <book>` | `/paper stop <book>`

`<book>` is a unit suffix. Accept it only if it matches `^[a-z0-9-]+$` AND appears in the inventory
below; otherwise refuse, and never interpolate it. The unit is `sibyl-paper-<book>.service`. Two books
are SYSTEM-scope: `econ-mm` and `vrp`. For those, every command below drops `--user` and runs
`sudo -n systemctl` / `sudo -n journalctl -u` on gmk. All the others are user-scope.

Inventory (including stopped units):
```bash
ssh gmk "systemctl --user list-units --all 'sibyl-paper-*' --no-pager; systemctl list-units --all 'sibyl-paper-*' --no-pager"
```

- `status` (read-only). With no book, the inventory above is the status. For one book:
  ```bash
  ssh gmk 'systemctl --user show -p ActiveState,SubState,UnitFileState,ExecMainStartTimestamp,ExecStart sibyl-paper-<book>.service'
  ```
  `ExecStart` is the config the book really runs. `systemctl cat` is not: config-file twins exist, e.g.
  `/etc/sibyl/paper-mlb.toml` and `configs/paper_mlb.toml`. Quote the timestamps you read.
- `start <book>` / `stop <book>`: CONFIRM with the operator first. Then read the live state and act, in
  ONE command, so a failed read stops the action, on that ONE unit only:
  ```bash
  ssh gmk 'systemctl --user is-active sibyl-paper-<book>.service; systemctl --user status sibyl-paper-<book>.service --no-pager >/dev/null && systemctl --user stop sibyl-paper-<book>.service'
  ```
  For `start`, replace the final `stop` with `start`. For econ-mm/vrp, run the same shape with `sudo -n systemctl`
  and no `--user`.
  Never `pkill`, and never touch more than the named unit. A plain `stop` leaves the unit ENABLED, so it
  comes back at the next boot or whenever something starts it. An operator action such as a restatement
  uses `disable --now` (see its runbook). A book whose checkpoint shows a restatement in flight refuses to
  boot by design (#2358); never force it.

After a start, watch its journal: `ssh gmk 'journalctl --user -u sibyl-paper-<book> -f'`, or
`sudo -n journalctl -u sibyl-paper-<book> -f` for econ-mm/vrp. Look for fills, risk-gate refusals and
kill-switch trips.
