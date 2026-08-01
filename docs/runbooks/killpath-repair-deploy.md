# Deploying the §4 kill-path repair (2026-07-31)

One-time ordering note for the deploy that ships PR #1601. After the first
successful `sibyl-options-sleeves` run this file is history — nothing here is a
recurring procedure.

## The situation

The repair changes the shape of `data/research/kill_recommendations.json`: the
writer now emits a stem-keyed `strategies` map beside the existing `verdicts`
list, and **the reader refuses any artifact that lacks `strategies`**.

The artifact currently on gmk predates the repair. So between deploying the code
and the next `sibyl-options-sleeves.timer` firing, `generate_decision_look.py`
will **hard-fail** with:

```
ValueError: … predates the kill-path repair (has 'verdicts', no 'strategies').
Reading it would report NO KILLS regardless of content.
```

## That failure is the feature

Do not "fix" it by relaxing the reader. The whole defect being repaired was that
a pre-fix artifact reads as **no kills** whatever it contains — verified against
an artifact recording a 193.4%-of-base drawdown, which returned `{}`. Silently
reading a stale file is precisely the failure mode; refusing it is the repair.

A broken pipeline must not be reported as "nothing to kill".

## Ordering

1. Deploy the code (`/gmk` or `scripts/deploy-local.sh`). No migration.
2. **Regenerate the artifact** rather than waiting for the 22:15 UTC timer:

   ```bash
   ssh gmk 'cd ~/sibyl && systemctl --user start sibyl-options-sleeves.service'
   ```

3. Confirm the new shape is present:

   ```bash
   ssh gmk 'python3 -c "import json;d=json.load(open(\"$HOME/sibyl/data/research/kill_recommendations.json\"));\
print(\"strategies:\", sorted(d.get(\"strategies\", {})));print(\"verdicts:\", len(d[\"verdicts\"]))"'
   ```

   Expect a `strategies` map keyed by **stem** (`ocaml_dispersion`, …, plus the
   bare `vrp_harvest_paper`) and a `verdicts` list of the same length. A
   `strategies` key that is present but EMPTY while `verdicts` is non-empty means
   `_by_stem` raised — check the journal for the oneshot.

4. Only then run any look.

## Two things that will look wrong and are not

**The python arm is scored from a one-run-old series.** `vrp_harvest_paper`'s
returns are written at 22:30 UTC by `sibyl-strat-returns`, fifteen minutes AFTER
the 22:15 oneshot that now evaluates its kill criterion. Immaterial — its
pre-registered criterion is "PSR < 0.2 after 60 daily obs", and one day cannot
flip a 60-observation window — but the number is genuinely T−1. Recorded in
amendment 03 §3.

**The kill column stops being uniformly empty.** Before this repair no sleeve
could ever be marked killed. Comparing an August look artifact to a July one and
finding kills where there were none is the repair working, not a regression. See
amendment 03 §2.

## If a kill fires

Nothing happens automatically, by design. A tripped criterion is **recorded**;
disabling a unit or flipping a manifest row to `excluded` is the operator's move
(amendment 03 §4). The §4 kill path's only role in the look is to mark a sleeve
`killed` in the verdict table.

## See also

- `docs/preregistration/2026-08-19-decision-protocol-amendment-03.md`
- `scripts/write_options_sleeve_returns.py` (`_by_stem`)
- `scripts/generate_decision_look.py` (`_load_kill_states`)
