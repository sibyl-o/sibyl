-- hunt_charges: every hunt CHARGE row of :'domain' and the generator fingerprint it spent
-- alpha on (audit gap 11, tau 2026-10-23 rulings a-c; a ledger read, fail closed).
-- Bury on charge: a spec with ANY validate_charge or forward_charge row is refused at V2
--   whatever its look did (PASS, FAIL, a shortfall, a crash, still in flight). Refusals
--   that spend no alpha (freeze UNDECIDABLE_AT_FREEZE, freeze_refused,
--   forward_charge_refused) are not read: they bury nothing.
-- reason_detail.generator_fingerprint is written by hunt._claim (hunt.generator_fingerprint:
--   window_id and season_id None, the key V2 checks). A row without it (written before the
--   field) comes back NULL, and the builder refuses the packet naming the row: never skipped.
-- NOT pinned to :'as_of' on purpose: a charge made after the cut still spent alpha.
--   train_end appears in p only so every committed query binds it.
-- The subject kind is spelled here as in hunt_windows.sql: the one-literal tripwire
--   (test_hunt.py) scans .py files; test_hunt_build_packets pins this text to verdicts'.
WITH p AS (SELECT DATE :'train_end' AS train_end, :'domain'::text AS dom)
SELECT verdict_id, stage, reason_detail->>'generator_fingerprint' AS generator_fingerprint
FROM research_verdicts, p
WHERE subject_kind = 'hunt_spec' AND domain = p.dom
  AND stage IN ('forward_charge', 'validate_charge')
ORDER BY verdict_id
