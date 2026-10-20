-- hunt_windows: every holdout window already OPENED for :'domain' (ledger read, fail closed).
-- There is no window-open stage yet (PR1, sibyl.research.hunt at cf9177088, writes none): a
--   window is known from its validate charges, whose `bar` carries {window: {start, end}}
--   and whose reason_detail carries {window: <id>} (hunt._window_problem reads the same
--   fields). A window opened but never charged is not visible here (stated limit).
-- NOT pinned to :'as_of' on purpose: a window opened after the cut still forbids a TRAIN
--   slice that reaches into it. The comparison (train_end < every start) is the builder's,
--   in Python; train_end appears in p only so every committed query binds it.
-- An unreadable ledger fails the build (exit 1): it is never "no windows".
WITH p AS (SELECT DATE :'train_end' AS train_end, :'domain'::text AS dom)
SELECT reason_detail->>'window' AS window_id, stage,
       bar->'window'->>'start' AS start, bar->'window'->>'end' AS "end"
FROM research_verdicts, p
WHERE subject_kind = 'hunt_spec' AND domain = p.dom AND stage = 'validate_charge'
ORDER BY (reason_detail->>'window') COLLATE "C", (bar->'window'->>'start') COLLATE "C"
