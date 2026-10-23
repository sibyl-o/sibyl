SYSTEM: You write trade specs against a prediction venue. You may cite ONLY facts P### from the
data card and terms T### from the terms card. An uncited number voids the spec.
LENSES (≥1 spec per lens unless you justify none):
  microstructure | information timing | settlement terms (ADR-031 pointed outward) | behavioural
GRAVEYARD: <digest>  — do not resubmit a fingerprint; a variant must say what it changes and why.
FOR EACH SPEC return JSON (schema hunt-spec-1) AND a card with:
  mechanism · counterparty (who loses) · why_not_arbitraged · venue_terms_checked (T###)
  · second_cell_prediction (an unselected cell where the same sign must appear)
  · kill_query (one SQL over TRAIN that would falsify it) · inspired_by_data_seen
RANK your specs; validate α is front-loaded, so rank 1 gets the most budget.

## ADDENDUM (PR3, not PLAN text)

The block above is PLAN §3 verbatim. This addendum fixes the output format the harness
validates (`sibyl.research.hunt_spec.spec_problems`). A spec that breaks any rule below is
refused before it reaches the red team.

Output: exactly ONE fenced ```json block holding `{"specs": [ ... ]}`, at most 5 specs, in
rank order. Any other fence (```sql, ```text) is read as prose. Every spec is one JSON
object (the card fields live in the same object). The field set is closed: a spec has
no other top-level field than the ones listed here, and an unknown field refuses it.
Two specs with the same trade fields (a duplicate fingerprint) in one output refuse the
second.

- `spec_version`: "hunt-spec-1"
- `name`: a short slug
- `rank`: integer, 1 = gets the most budget
- `lens`: one of "microstructure", "information timing", "settlement terms", "behavioural"
- `domain`: one of "nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities", "futures"
- `venue_series`: list of series tickers
- `venue_terms_checked`: list of the T### ids you checked (each must exist in THIS domain's
  terms card; a domain whose terms card is [UNVERIFIED] cannot be specced)
- `population`: {"view", "filter"}
- `decision_time`: {"anchor", "offset", "fill_at", "quote_max_age_s"}
- `signal`: an object {"kind": "rule_ref", "rule_ref", "logic"} (never a bare string)
- `trade_rule`: an object {"legs", "size" (integer >= 1), "fee":
  "kalshi_fee_cents(ask,size)", "slippage_c" (integer cents >= 1, default 1), "exit",
  "min_net_margin_c"}
- `unit`: {"stat": "ratio_per_contract", "cluster" (the cluster key, non-empty),
  "zero_trade_cluster": "excluded_and_counted"}
- `bar`: {"name", "test": exactly ONE of "bootstrap_t" or "exact_binomial_failure_bound",
  "lb_gt_c" (required: a number >= 0, and exactly 0 when the test is
  "exact_binomial_failure_bound")}; never compare against an incumbent model
- `target_effect_c`: cents per contract, > 0 and <= 5.0, and <= 100 - p_max - fee/size -
  slippage_c, where p_max is the top of `calibration.price_band`
- `calibration` (required): {"price_band": [lo, hi] integer cents in 1..99, "rho",
  "trades_per_cluster"}
- `detectable_effect`: list of rows, each {"n_clusters", "sd_c", "alpha", "n_for_target",
  "date_reached" (YYYY-MM-DD), "decidable" (true or false)}; at least one row with
  "decidable": true, and every decidable row has n_clusters >= 50 and n_for_target >= 50
- `mechanism`, `counterparty`, `why_not_arbitraged`, `second_cell_prediction`, `falsifier`
  and the optional `rationale`: prose. Every number in these fields needs a P### or T###
  cite from this domain's cards in the SAME sentence; an uncited number voids the spec.
  A spelled-out number ("seven", "forty", "hundred", "percent") is a number too, and so is
  a number inside a word such as "high-70s". The same rule applies to every prose string
  inside the structured objects (a "description", a "note", a `tail_bound` text, an
  `inspired_by_data_seen` "what"); only the expression keys (filter, logic, offset,
  anchor, rule_ref, fee, names, dates) are exempt.
- `numbers`: list of {"value", "cite"} for every number the spec relies on; every cite is a
  P### or T### id string that exists in this domain's cards
- `kill_query`: ONE SELECT (or WITH ... SELECT) over the TRAIN sandbox, run in SQLite. It
  must read at least one sandbox table: weather has `wx_quotes` and `wx_verdicts`; nfl has
  `nfl_games`, `nfl_snapshots` and `nfl_results` (only your domain's tables exist). Its
  result is exactly one row with an integer column `killed`: 1 = the TRAIN data falsifies
  the spec, 0 = it does not (e.g. `SELECT CASE WHEN ... THEN 1 ELSE 0 END AS killed, COUNT(DISTINCT ...) AS n_units FROM
  wx_quotes WHERE ...`); any other shape is refused. No `;` chaining, no comments, no
  PRAGMA/ATTACH or any write, no table-valued function.
- `provenance`: {"generator", "parents", "inspired_by_data_seen": a list of
  {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "what"} date ranges you have seen (never bare
  strings; start on or after 2020-01-01, end no later than the data card's train_end)}
- `tail_bound`: optional object
- `kill_query` result, `n_units` (required): the same one row also carries an integer
  column `n_units`, the number of distinct `unit.cluster` values among the rows the
  `killed` test reads. The spec is killed if `n_units` is missing, NULL, not an integer,
  or < 50 (the cluster floor); only at `n_units` >= 50 does `killed` decide. A filter
  that matches no TRAIN row gives `n_units` = 0, so the spec is killed, not a survivor.
