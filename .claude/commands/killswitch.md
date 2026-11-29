Inspect, clear, or investigate kill-switch halts.

Usage: /killswitch [status|clear <strategy>|investigate] [flags]

There are three distinct kill-switch concepts — be precise about which one:
- **strategy halts** — per-strategy drawdown halts (`sibyl kill-switches`, CLI
  surface: `check`/`list`/`clear`; the advertised `status` is NOT implemented).
- **the 6-layer RiskManager gate** — per-signal, not a persistent flag.
- **trip investigation** — the `kill_switch_investigator` flywheel fires on
  `NOTIFY sibyl_kill_switch` (CRITICAL reasons only, 24h dedup).

## status (default)

Show current strategy halt state plus the live drawdown check:
```bash
uv run sibyl kill-switches list      # which strategies are HALTED vs active
uv run sibyl kill-switches check     # drawdown vs threshold per strategy
```
Format the two together: strategy | state | dd% | threshold | n_trades | reason.

## clear <strategy>

Operator-acked clear of one strategy's halt flag, then verify it doesn't re-trip:
```bash
uv run sibyl kill-switches clear <strategy> --reason "<why>"
```
Stop the book's unit first: a running trader rewrites its checkpoint from memory.
A weather book is refused outright (`WeatherClearRefused`, every clear path). A `ruin`
latch is refused without `--ruin`
(`uv run sibyl kill-switches clear <strategy> --reason "<why>" --ruin`), and only this
CLI can pass it; the book's next boot re-checks its equity and trips again unless it is
back above the ruin floor.

After clearing, re-run `list` to confirm `active`. If it immediately re-halts,
the underlying drawdown is still breached — do NOT loop-clear; investigate.

⚠️ Before clearing, sanity-check it's not a zombie process re-tripping (stray
PIDs from an old checkout). `scripts/zombie_check.sh`.

## investigate

Hand off to the **kill-switch-investigator** subagent for root-cause + draft PR.
That agent wraps `scripts/replay_kill_switch_investigations.py`
(`--since "-72h"` | `--trip-id <id>` | `--force` | `--dry-run`). Use it to
re-investigate a stale trip or batch-replay to spot a pattern — the daemon only
auto-fires on live CRITICAL trips, so this is the only on-demand surface.
