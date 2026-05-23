# Bates `stress_headroom` shadow-soak runbook

**Status:** ready to fire after PR #357 merges to `main` and gmk pulls.
**Owner:** operator (gmk side).
**Duration:** ≥ 7 days of consecutive runs before flipping `--enable-bates` into production.

## Goal

Compare the new Bates Monte Carlo `stress_headroom` value (PR #357) against the existing SVI left-wing-slope **proxy**, on the live Festina universe, for one week of trading days. Confirm:

1. **Sign agreement** ≥ 80% of tickers (both proxy and Bates agree the surface is risk-on or risk-off).
2. **Magnitude plausibility** — mean absolute deviation < 0.10 in `tail_headroom`. The two metrics aren't required to match (different definitions); they just need to live on the same scale.
3. **No crashes** in `journalctl --user -u sibyl-festina-bates-shadow.service`.

Once met, flip `--enable-bates` into `sibyl-dx-festina-writer.service` permanently.

## Enable

After PR #357 merges and `git pull` runs on gmk (post-receive hook or manual):

```bash
ssh gmk
cd /home/sibyl/sibyl
bash scripts/sync_user_units.sh   # picks up the new shadow unit
systemctl --user enable --now sibyl-festina-bates-shadow.timer
systemctl --user list-timers --all | grep bates
```

The first run fires the next 23:00 ET (03:00 UTC). Check after first fire:

```bash
journalctl --user -u sibyl-festina-bates-shadow.service --since "1 hour ago"
ls /tmp/sibyl-dx/shadow/                            # archive dirs by date
cat /tmp/sibyl-dx/shadow/$(date -u +%Y-%m-%d)/proxy.json | jq '.scores | length'
cat /tmp/sibyl-dx/shadow/$(date -u +%Y-%m-%d)/bates.json | jq '.scores | length'
```

## Daily one-line check

```bash
ssh gmk "journalctl --user -u sibyl-festina-bates-shadow.service --since '24h ago' | grep shadow-soak"
```

Expected line shape:

```
shadow-soak: tickers=304 sign_agree=261/304 (86%) mean_abs_diff=0.0612
top-5 disagreements (ticker | bates - proxy | proxy | bates):
  TSLA   +0.0421  -0.1100  -0.0679
  NVDA   -0.0312  -0.0950  -0.1262
  ...
```

## End-of-soak: weekly aggregate

After 7+ days:

```bash
ssh gmk "ls -la /tmp/sibyl-dx/shadow/"
# Pull all dated proxy/bates pairs, compute weekly sign-agreement rate
ssh gmk "python3 - <<'PY'
import json, glob, pathlib
root = pathlib.Path('/tmp/sibyl-dx/shadow')
days = sorted(d for d in root.iterdir() if d.is_dir())
weekly = []
for d in days:
    p = json.load(open(d / 'proxy.json'))['scores']
    b = json.load(open(d / 'bates.json'))['scores']
    common = set(p) & set(b)
    agreed = sum(1 for t in common if (p[t]['tail_headroom']<0) == (b[t]['tail_headroom']<0))
    weekly.append((d.name, len(common), agreed))
print('date           tickers  sign_agree')
for d, n, a in weekly:
    print(f'{d}  {n:7d}  {a}/{n}  ({100*a/n:.0f}%)')
PY"
```

## Promote to production

If the gate passes, edit `deploy/systemd-user/sibyl-dx-festina-writer.service` ExecStart to append `-enable-bates`, commit, deploy, and disable the shadow timer:

```bash
# On gmk
systemctl --user disable --now sibyl-festina-bates-shadow.timer
systemctl --user daemon-reload
systemctl --user restart sibyl-dx-festina-writer.service
```

Then update `TODOS.md` [O4] entry to note the production flip-on date, and delete the `/tmp/sibyl-dx/shadow/` archive after a final tarball backup.

## Failure modes

| Symptom | Likely cause | Fix |
|---|---|---|
| `no proxy stress_headroom.json` in journal | 22:15 production writer didn't run | check `sibyl-dx-festina-writer.service` status |
| `festina-write -enable-bates failed` | Bates calibration crash on a live surface | inspect `bates_run.log` in the day's archive dir |
| Sign-agreement < 50% across many days | Bates is calibrating to nonsense | check input feeds: `realized_tail.json`, `spot_prices.json`, `options_chain.json` are all fresh |
| Mean absolute diff > 0.5 | Magnitudes don't line up | likely the Bates MC needs more paths or different sub-step count; bump `n_paths` to 50k |

## Roll back

```bash
ssh gmk
systemctl --user disable --now sibyl-festina-bates-shadow.timer
rm -rf /tmp/sibyl-dx/shadow
```

Nothing else touches production — the wrapper restores the proxy on every run.
