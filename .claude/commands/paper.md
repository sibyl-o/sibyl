Check or control one paper book on gmk. Every paper book runs there under systemd, never on this Mac.

Usage: `/paper status [book]` | `/paper start <book>` | `/paper stop <book>`

`<book>` is the unit suffix: the unit is `sibyl-paper-<book>.service`. Most are user-scope (for example
`weather`, `weather-ensemble`, `economics`, `mlb`, `nfl`, `nhl`, `equities`, `futures`). Two are
SYSTEM-scope: `econ-mm` and `vrp`. For those, use `sudo systemctl …` without `--user`. List them:

```bash
ssh gmk "systemctl --user list-units 'sibyl-paper-*' --no-pager; systemctl list-units 'sibyl-paper-*' --no-pager"
```

- `status` (read-only; with no book, every paper unit):
  ```bash
  ssh gmk 'systemctl --user show -p ActiveState,SubState,ExecMainStartTimestamp sibyl-paper-<book>.service'
  ssh gmk 'systemctl --user show -p ExecStart sibyl-paper-<book>.service'   # the config it really runs
  ```
  `ExecStart` is what runs. `systemctl cat` is not: config-file twins exist, e.g. `/etc/sibyl/paper-mlb.toml`
  and `configs/paper_mlb.toml`. Quote the timestamps you read.
- `start <book>` / `stop <book>`: CONFIRM with the operator first. Read the unit's live state first
  (the action-predicate hook requires it), then act on that ONE unit:
  ```bash
  ssh gmk 'systemctl --user status sibyl-paper-<book>.service --no-pager | head -3'
  ssh gmk 'systemctl --user stop sibyl-paper-<book>.service'     # or: start
  ```
  Never `pkill`, and never stop more than the named unit. A plain `stop` lasts until the next boot;
  `disable --now` is what an operator action such as a restatement uses (see its runbook).
  A book whose checkpoint shows a restatement in flight refuses to boot by design (#2358); never force it.

After a start, watch the book's journal (`ssh gmk journalctl --user -u sibyl-paper-<book> -f`) for fills,
risk-gate refusals and kill-switch trips.
