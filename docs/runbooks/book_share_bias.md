# Book-share bias runbook (PR-6c / FU2, updated PR-7)

Closes the FU2 chain. `PortfolioOrchestrator` splits the total bankroll
between the equities book (Festina) and the futures book (TSMOM
overlay) per ADR-003, with a stress signal driving dynamic adjustment
around the configured 70/30 baseline. This runbook documents the
operator-facing surface.

## Bias source (FU2 PR-7)

The stress signal comes from one of three sources, selected by the
`SIBYL_FU2_BIAS_SOURCE` env var:

| Source | Signal | Cost | When to use |
|---|---|---|---|
| `vix` (**default**) | VIX z-score from FRED `VIXCLS` | **free** | Production default — works today against already-ingested data |
| `es_bates` | ES Bates stress-headroom surface (#387) | CME futures-options market data (~$50/mo, IBKR retail doesn't sell it) | Only if a CME FOP data feed lands |
| `disabled` | none — static 70/30 | free | Pin the baseline; no dynamic adjustment |

**Why VIX is the default**: the ES Bates path needs CME futures-options
market data. IBKR retail does not sell `CME/FOP/Top` (confirmed
2026-05-28 — the only bundled FOP feed is ICE Futures U.S. at $142/mo,
wrong exchange). Specialized vendors (Databento, CQG) charge $40-60/mo,
unjustifiable for a paper-trading system with no revenue path. VIX is
~0.95 daily-correlated with ES realized vol, free via FRED, and already
on disk at `data/crypto/macro_VIXCLS.parquet`.

## Daily cycle

`sibyl-allocate.timer` fires Sun 00:30 UTC weekly (and ad-hoc on
demand). It invokes:

```
sibyl allocate --book-split --apply-book-bias \
  --output data/allocation.json \
  --book-output data/book_allocation.json
```

Both flags default `True` — no env-flag opt-in required. The bias
source's built-in kill-switches make it safe by default:

**VIX source** (default):
1. **VIX unavailable** (parquet missing) → `biased=False, reason="vix_unavailable"`
2. High VIX vs rolling baseline → `vix_stress_detected` → futures_share toward floor
3. Low VIX → `vix_favorable` → futures_share toward ceil

**ES Bates source** (`SIBYL_FU2_BIAS_SOURCE=es_bates`):
1. **ES artifact missing** → `biased=False, reason="es_artifact_missing"`
2. **Sign disagreement with equity proxy** → `biased=False, reason="sign_disagreement_with_equity_proxy"`

**Either source**:
- `apply_book_bias=False` in `OrchestratorConfig` → bias path skipped
  entirely, `book_bias_applied` is `None`
- `SIBYL_FU2_BIAS_SOURCE=disabled` → same

With the VIX default, the bias activates on the FIRST allocate cycle
after `data/crypto/macro_VIXCLS.parquet` is present (which it already
is via the economics ingest) — no multi-week soak required.

## Status probe

`scripts/check_book_budget.py` is the operator's daily health check.
Exit codes feed cron / chatops / dashboard:

| Exit | Meaning |
|---|---|
| 0 | Bias active — soak signal cleared, recommended share applied |
| 1 | Base only — bias function fired but a kill-switch declined (ES missing or sign disagreement). Operator action: none; waiting on soak |
| 2 | Stale — artifact older than `--max-age-hours` (default 24h). Operator action: `systemctl --user start sibyl-allocate.service` |
| 3 | Absent — file missing. Allocator hasn't run with `--book-split` yet. Operator action: enable the timer |

Sample green output:
```json
{
  "status": "biased",
  "reason": "bias active",
  "age_hours": 0.5,
  "domains": {
    "equities": {"weight": 0.75, "bankroll_cents": 750000},
    "futures": {"weight": 0.25, "bankroll_cents": 250000}
  },
  "book_bias_applied": {
    "biased": true, "reason": "stress_detected",
    "futures_share": 0.25, "es_mean": -0.15
  }
}
```

## Consumer wiring

Two daemons consume `data/book_allocation.json`:

**LiveTrader** (`paper_futures.toml`, `paper_equities.toml`) — uses the
existing `_read_allocation_cap()` path. After the primary
`allocation.json` lookup, falls back to `book_allocation.json` if the
domain (`equities` or `futures`) isn't in the primary file. Wired
in PR-6a (#419), no config changes required.

**Festina CLI** (`sibyl festina execute`) — opt-in via
`SIBYL_BOOK_BUDGET_ENABLED=1` env var + `--read-allocation-from
data/book_allocation.json` flag. When both set, overrides the
operator-supplied `--capital`. Off by default.

## Operator activation sequence

```bash
ssh gmk
cd /home/sibyl/sibyl
git pull

# 1. Verify the timer is installed (should already be from earlier work)
systemctl --user list-timers sibyl-allocate.timer

# 2. Run a one-shot to populate the file
systemctl --user start sibyl-allocate.service
journalctl --user -u sibyl-allocate.service --since "5 minutes ago"

# 3. Verify the artifact
cat data/book_allocation.json | jq '.book_bias_applied'
# Expected initially: {"biased": false, "reason": "es_artifact_missing"}
# (until the ES soak produces es_stress_headroom.json with sign agreement)

# 4. Run the probe — should exit 1 (base_only) at first
.venv/bin/python scripts/check_book_budget.py
echo "exit: $?"

# 5. (Optional) Wire Festina CLI to consume:
echo "SIBYL_BOOK_BUDGET_ENABLED=1" | sudo tee -a /etc/sibyl/env
# Edit Festina executor systemd unit to add:
#   --read-allocation-from data/book_allocation.json
sudo systemctl restart --user sibyl-festina-execute.timer
```

## Bias activation timeline

The bias only fires after ALL of these are true:
1. `SIBYL_FESTINA_ES_BATES_ENABLED=1` set on `sibyl-dx-festina-writer.service`
2. Daily `sibyl-dx-festina-writer.timer` has produced `es_stress_headroom.json`
3. The 7-day soak per `docs/runbooks/es_bates_shadow_soak.md` produces
   sign agreement with the equity proxy

Expected timeline from a fresh deploy: ~1-2 weeks before the bias
starts mutating the configured 70/30 base.

## Failure modes

| Symptom | Diagnosis | Fix |
|---|---|---|
| Probe exit 1 indefinitely | Soak hasn't produced sign agreement | Watch `/api/portal/festina/es-stress-soak` panel; verify `sibyl-dx-festina-writer.service` is firing |
| Probe exit 2 (stale) | `sibyl-allocate.timer` failed | `journalctl --user -u sibyl-allocate.service` |
| Probe exit 3 (absent) | Timer never enabled | `systemctl --user enable --now sibyl-allocate.timer` |
| `book_bias_applied.reason="sign_disagreement_with_equity_proxy"` for >7 days | ES Bates calibration vs equity proxy is structurally unstable | Defer auto-bias by setting `apply_book_bias=False` in `configs/allocation.toml`; investigate Bates calibration on the dashboard |
| futures bankroll mutating wildly between cycles | Tanh saturation too sensitive | Tune `book_default_weights` or pass a custom `saturation` via the CLI's allocation config |

## Cross-references

- Substrate: PR-6a (#419) — `allocate_book_split()` + book domain config
- Bias wiring: PR-6b (#420) — `_apply_book_bias()` private method
- ES soak runbook: `docs/runbooks/es_bates_shadow_soak.md`
- Bias function: `src/sibyl/trading/es_stress_bias.py`
- Reader: `src/sibyl/ipc/festina_artifacts.py`
- Tracking: TODOS Tier 3+ §FU2
