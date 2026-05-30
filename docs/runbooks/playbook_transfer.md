# Runbook — Cross-domain playbook transfer

Mirror of `docs/runbooks/cross_domain_priors.md` for procedural playbooks.
Each bridge in `configs/playbook_bridges.toml` permits **transferable**
playbooks distilled in a source domain to surface to a target domain via
`PlaybookStore.lookup_with_bridges`. All bridges ship disabled.

## What transfers

Only playbooks with `transferable = true` are eligible. The synthesizer
(`scripts/playbook_synthesis.py`) sets this flag when it judges a
procedure domain-agnostic (e.g. a recalibration-window response to macro
drift). Domain-specific playbooks never transfer regardless of bridge
state.

## Enabling a bridge (per-bridge 4-week soak)

1. **Pre-check** — confirm the source domain has ≥1 active transferable
   playbook with `success_score ≥ 0.6`:
   ```bash
   uv run python -c "from sibyl.learning.playbook_store import PlaybookStore; \
     print([p.to_dict() for p in PlaybookStore().list_active() if p.transferable])"
   ```
2. **Soak (weeks 0-4)** — leave `enabled = false`. Each week, eyeball
   whether the source playbook *would* have helped the target domain's
   trips (compare signatures in `/api/portal/playbooks`).
3. **Flip** — set `enabled = true` for the single bridge in
   `configs/playbook_bridges.toml`. Commit + `git pull` on gmk. No
   restart needed; `default_registry()` reloads per process.
4. **Watch (weeks 4-8)** — monitor the target domain's playbook
   application success rate (`times_succeeded/times_applied`). If the
   transferred playbook's score drops below 0.3 it auto-deprecates
   (`recompute_scores`), and you should flip the bridge back off.

## Rollback

Set `enabled = false` and commit. Transferred playbooks vanish from
target-domain lookups on the next process cycle. In-domain playbooks are
unaffected.

## Invariants

- Disabled bridge ⇒ `lookup_with_bridges` == `lookup_by_signature`
  (in-domain only). Verified by `tests/unit/learning/test_playbook_bridges.py`.
- Transfer is advisory prompt context only — it never alters sizing or
  risk gates (same guardrail as the conditioner).
