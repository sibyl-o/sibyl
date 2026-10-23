-- wx20_verdict_table: does the weather-20 research verdict table (#2676) exist yet?
-- One row: present (bool). train_end / as_of are echoed only so every committed query is
-- bound to both (the builder's contract); nothing here reads a dated row.
SELECT to_regclass('public.' || :'wx20_verdict_table') IS NOT NULL AS present,
       to_char(DATE :'train_end','YYYY-MM-DD') AS train_end_bound,
       TIMESTAMPTZ :'as_of' AS as_of_bound
