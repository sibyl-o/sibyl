Run position reconciliation on demand (all targets, or one config+domain).

Usage: /reconcile [--config <cfg> --domain <d>] [--show-history]

`daily_reconcile.py` normally runs only on the 17:00 UTC timer. This exposes it
on demand — useful when one book looks off, since `reconciliation_escalation`
(consecutive mismatches) is a kill-switch trip cause.

## Steps

1. **Run the reconciliation**:
   ```bash
   # All default targets (paper books + equities-Alpaca for Festina):
   uv run python scripts/daily_reconcile.py

   # A single target — NOTE: --config and --domain must be used TOGETHER:
   uv run python scripts/daily_reconcile.py --config <cfg> --domain <d>
   ```
   (There is no bare `--domain`; pass both or neither.)

2. **Report per target**: clean vs mismatch, the magnitude (in cents), and
   whether it's drifting. Money is integer cents — never reformat as float.

3. **Escalation check** (`--show-history`): tail each target's history and warn
   if the last few entries are all non-clean — that's the precursor to a
   `reconciliation_escalation` halt. If you see it, do NOT just clear the
   eventual kill-switch; hand off to the **paper-ledger-debugger** agent for
   root cause (recent drift was `MESM26` futures contamination, not a fee/rounding
   issue — the obvious hypotheses were wrong).

## Notes

- This command only *runs* reconciliation + summarizes. Deep diagnosis (tracker
  invariant from hard state, contamination scan, checkpoint-vs-PG diff) is the
  paper-ledger-debugger agent's job — keep the two separate.
- Post-#668 there are no false-positive reconciliation halts, so a fresh
  mismatch is real signal.
