\timing on
BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE alpha_event_ledger ADD COLUMN prob_convention TEXT NOT NULL DEFAULT 'unknown', ADD COLUMN prob_convention_basis TEXT;
ALTER TABLE alpha_event_ledger ADD CONSTRAINT ael_prob_convention_valid CHECK (prob_convention IN ('p_yes','unknown','not_p_yes','not_probability')) NOT VALID;
ALTER TABLE alpha_event_ledger ADD CONSTRAINT ael_prob_convention_basis_required CHECK (prob_convention = 'unknown' OR (prob_convention_basis IS NOT NULL AND prob_convention_basis ~ '[^[:space:]]')) NOT VALID;
ALTER TABLE alpha_event_ledger VALIDATE CONSTRAINT ael_prob_convention_valid;
ALTER TABLE alpha_event_ledger VALIDATE CONSTRAINT ael_prob_convention_basis_required;
SELECT count(*) AS rows, pg_size_pretty(pg_total_relation_size('alpha_event_ledger')) AS size_after_add FROM alpha_event_ledger;
ROLLBACK;
SELECT count(*) AS cols_after_rollback FROM information_schema.columns WHERE table_name='alpha_event_ledger' AND column_name LIKE 'prob_convention%';
