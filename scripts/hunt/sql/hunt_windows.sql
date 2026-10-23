-- hunt_windows: every holdout window already OPENED for :'domain' (ledger read, fail closed).
-- A window is known from two kinds of record, and either one forbids TRAIN overlap:
--   * its window_open record (hunt.open_window, the operator action, written before any
--     charge): reason_detail {window: <id>, holdout: {start, end}};
--   * its validate charges (hunt._claim): bar {window: {start, end}}, reason_detail
--     {window: <id>} (hunt._window_problem reads the same fields).
--   A window opened and charged returns one row per record; the builder checks each.
--   Every window_open record is read, whatever its later status: a retired window's
--   holdout was still a holdout.
-- NOT pinned to :'as_of' on purpose: a window opened after the cut still forbids a TRAIN
--   slice that reaches into it. The comparison (train_end < every start) is the builder's,
--   in Python; train_end appears in p only so every committed query binds it.
-- An unreadable ledger fails the build (exit 1): it is never "no windows".
WITH p AS (SELECT DATE :'train_end' AS train_end, :'domain'::text AS dom),
w AS (
    SELECT reason_detail->>'window' AS window_id, stage,
           bar->'window'->>'start' AS start, bar->'window'->>'end' AS "end"
    FROM research_verdicts, p
    WHERE subject_kind = 'hunt_spec' AND domain = p.dom AND stage = 'validate_charge'
    UNION ALL
    SELECT reason_detail->>'window' AS window_id, stage,
           reason_detail->'holdout'->>'start' AS start, reason_detail->'holdout'->>'end' AS "end"
    FROM research_verdicts, p
    WHERE subject_kind = 'hunt_spec' AND domain = p.dom AND stage = 'window_open'
)
SELECT window_id, stage, start, "end"
FROM w
ORDER BY window_id COLLATE "C", start COLLATE "C", stage COLLATE "C"
