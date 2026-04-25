# Deribit Paper Trading Activation (OCaml DX)

Activation procedure for the OCaml Sibyl-DX vol-arb strategy on Deribit
in **paper mode**. The pieces — exchange client, vol-arb strategy, edge
scanner, IPC bridge, paper config — already exist in tree (see
`ocaml/README.md` and `CLAUDE.md` "OCaml Sibyl-DX"). This runbook only
covers how to wire them together and start the service.

> **Production status:** ADR-002 (2026-04-18) restricts live derivatives
> trading. This setup is paper-only. The OCaml binary stays in
> paper-mode unless `DERIBIT_CLIENT_ID` / `DERIBIT_CLIENT_SECRET` are set
> in `/etc/sibyl/env`, and even then `paper_mode = true` in the config
> keeps it from routing real orders.

## Prerequisites

| Item | Where | Verify |
|------|-------|--------|
| OCaml 5.4.1 + opam switch | `ocaml/sibyl_dx.opam` | `opam switch show` |
| Built binary | `ocaml/_build/default/bin/main.exe` | `ls -l` |
| Python paper-deribit config | `configs/paper_deribit.toml` | already in repo |
| OCaml vol-arb config | `ocaml/configs/paper_vol_arb.toml` | already in repo |
| Edge scanner script | `scripts/edge_scanner_service.py` | already in repo |
| Systemd unit | `deploy/systemd/sibyl-dx-deribit-paper.service` | new (this runbook) |
| Python build / IPC tests | `tests/integration/test_deribit_paper_pipeline.py` | new (this runbook) |
| `/tmp/sibyl-dx` writable | host `/tmp` | `touch /tmp/sibyl-dx/_probe` |

## 1. Build the OCaml binary

The OCaml engine isn't built on the dev Mac — it lives on the GMK host.
Run the build script there:

```bash
cd /home/sibyl/sibyl
bash deploy/scripts/build_ocaml_dx.sh           # build only
bash deploy/scripts/build_ocaml_dx.sh --test    # build + dune test
```

The script `eval $(opam env)`-s the local switch, then runs
`dune build bin/main.exe`. Exit code is non-zero if anything fails.

## 2. Configs at a glance

### Python side — `configs/paper_deribit.toml`

```toml
paper_mode = true

[dx_bridge]
enabled = true
base_dir = "/tmp/sibyl-dx"
heartbeat_interval_s = 5.0
position_stale_s = 30.0
signal_instruments = ["BTC-PERPETUAL", "ETH-PERPETUAL"]

[dx_bridge.deribit]
enabled = true
mode = "vol_arb"
min_divergence_pct = 5.0
assets = ["BTC", "ETH"]
```

### OCaml side — `ocaml/configs/paper_vol_arb.toml`

```toml
[exchange]
paper_mode = true
testnet = true

[strategy]
name = "vol_arb"

[vol_arb]
entry_z = 2.0
exit_z = 0.5
max_lots = 5
refit_ticks = 10
hedge_instrument = "BTC-PERPETUAL"
```

The OCaml binary uses `paper_mode = true` and never touches real money.

## 3. Start command (manual, dry-run)

To exercise the pipeline once without systemd:

```bash
# Terminal 1 — Python edge scanner (writes /tmp/sibyl-dx/deribit_edges.json)
cd /home/sibyl/sibyl
uv run python scripts/edge_scanner_service.py \
    --config configs/paper_deribit.toml \
    --deribit \
    --once

# Terminal 2 — OCaml vol arb consumer (paper mode)
cd /home/sibyl/sibyl
ocaml/_build/default/bin/main.exe paper \
    -config ocaml/configs/paper_vol_arb.toml
```

Confirm `/tmp/sibyl-dx/deribit_edges.json` was written between the two
commands (`ls -lh /tmp/sibyl-dx/`).

## 4. Start command (systemd)

```bash
# Pull units, then enable + start
sudo systemctl daemon-reload
sudo systemctl enable --now sibyl-edge-scanner.service
sudo systemctl enable --now sibyl-dx-deribit-paper.service

# Check status
systemctl status sibyl-dx-deribit-paper.service
journalctl -u sibyl-dx-deribit-paper.service -f --since "5 min ago"
```

## 5. Expected log lines

Healthy startup writes lines like:

```
sibyl-dx-deribit-paper[123]:   Sibyl-DX Paper Trading v0.3.0
sibyl-dx-deribit-paper[123]:   Strategy    : vol_arb
sibyl-dx-deribit-paper[123]:   Instruments : BTC-27JUN26-100000-C, ...
sibyl-dx-deribit-paper[123]:   Checkpoint  : data/dx_paper_vol_arb_checkpoint.json
sibyl-dx-deribit-paper[123]:   No checkpoint found — starting fresh
sibyl-dx-deribit-paper[123]:   IPC bridge initialized
```

The Python edge scanner prints:

```
edge_scanner: Edge Scanner Service started (poll=30s, ..., deribit=True, ipc=/tmp/sibyl-dx)
edge_scanner: Deribit scan: 7 vol arb edges written
```

If you see `Deribit scan: 0 vol arb edges written` repeatedly, that's
expected during quiet markets — the scanner only writes records where
`abs(model_prob - options_prob) > 0.05`.

## 6. Kill switch / shutdown

The systemd unit accepts SIGTERM. The OCaml trader's signal handler
runs the graceful shutdown sequence (cancel orders → flatten → write
checkpoint → halt IPC → log).

```bash
sudo systemctl stop sibyl-dx-deribit-paper.service
# Confirm the halt sentinel was cleared (or remove it manually if
# the next start refuses to begin):
ls /tmp/sibyl-dx/halt.json && cat /tmp/sibyl-dx/halt.json
```

The `ExecStartPre=clear_shutdown_halt.sh` step in the unit removes
shutdown-origin halts on the next start so you don't have to manually
delete `halt.json` (matches the `sibyl-dx-paper.service` pattern from
2026-04-19). Operationally-tripped halts (kill switch, data quality)
remain in place.

To force-halt without taking the service down:

```bash
echo '{"reason":"manual","at":"'"$(date -u +%FT%TZ)"'"}' \
    > /tmp/sibyl-dx/halt.json
```

The next OCaml cycle will read `halt.json`, refuse to send orders, and
log `halt sentinel detected`.

## 7. Verifying the pipeline (smoke test)

```bash
uv run pytest tests/integration/test_deribit_paper_pipeline.py -v
```

Eight assertions cover: IPC roundtrip, required fields on every record,
empty-list handling, both configs present on disk, the systemd unit is
well-formed, the build script is present + executable, and (when the
OCaml binary is built) `main.exe -help` resolves the `paper` subcommand.

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `IPC base_dir is a symlink` | someone replaced `/tmp/sibyl-dx` | `rm /tmp/sibyl-dx && mkdir -m 700 /tmp/sibyl-dx` |
| OCaml binary not found | build never ran on this host | `bash deploy/scripts/build_ocaml_dx.sh` |
| `Deribit scan: 0 vol arb edges` for hours | OptionsFetcher network failure | check `journalctl -u sibyl-edge-scanner.service` for `Deribit scan failed` |
| `WARNING: checkpoint was killed` | prior session ended on kill-switch trip | the trader auto-resets on next start; investigate root cause in `data/dx_paper_vol_arb.jsonl` |
| `No valid instruments configured` | instrument parser rejected entries | confirm `[general] instruments = [...]` in `ocaml/configs/paper_vol_arb.toml` |

## References

- `ocaml/README.md` — full module map and phase history.
- `CLAUDE.md` "OCaml Sibyl-DX" section — production hardening + risk hierarchy.
- `scripts/edge_scanner_service.py` — `_scan_deribit_cycle()` is the IPC writer.
- `src/sibyl/ipc/bridge.py` / `ocaml/lib/ipc/bridge.ml` — both sides of the IPC contract.
