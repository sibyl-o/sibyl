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
- `decision_time`: {"anchor", "offset_s", "quote_max_age_s"}, the exact per-domain values in
  the DECISION TIME AND FILL block of the user message (rendered from the harness). That
  block's shapes REPLACE every other decision_time shape, including any PLAN §3 text or
  older example with `offset` or `fill_at`: no other keys are allowed. `offset_s` and
  `quote_max_age_s` are JSON integers (seconds, never a decimal or a string), and
  `quote_max_age_s` is > 0 and within the block's bound for the domain.
- `signal`: an object {"kind": "rule_ref", "rule_ref", "params", "logic"} (never a bare
  string). `rule_ref` is one entry of the input's RULE CATALOG block, written exactly as
  listed ("sibyl.research.hunt_rules:<name>"), and `params` holds EVERY parameter that
  entry lists, with the listed types, and no other key; write `require_two_sided` as an
  explicit true or false. A rule_ref outside the catalog, or params that do not bind, is
  refused (RULE_REF). The harness runs that rule, not your `logic` prose (never read).
  Your `kill_query` must select the SAME population the rule trades: the same side, the
  same ask band on the side bought (inclusive; NO's ask is 100 - yes_bid), the same
  half-open time-to-close band on the sandbox's `ttc_h` (`ttc_h >= lo AND ttc_h < hi`), and
  the same two-sidedness (`yes_bid >= 1 AND yes_ask <= 99 AND yes_ask > yes_bid` exactly
  when require_two_sided is true).
- `trade_rule`: an object {"legs": [{"side": "rule", "price": "ask"}], "size" (integer >= 1),
  "fee": "kalshi_fee_cents(ask,size)", "slippage_c" (integer cents >= 1, default 1), "exit":
  "settlement"}, plus the domain's "fill_mode" when the DECISION TIME AND FILL block
  requires one; legs and exit are required, legs, exit and fee take exactly these values,
  and there is no "min_net_margin_c" (the harness never applies it)
- `unit`: {"stat": "ratio_per_contract", "cluster" (the cluster key, non-empty; weather:
  exactly "cluster_key"), "zero_trade_cluster": "excluded_and_counted"}
- `bar` (required): {"name", "test": exactly ONE of "bootstrap_t" or "exact_binomial_failure_bound",
  "lb_gt_c" (required: a finite number >= 0, and exactly 0 when the test is
  "exact_binomial_failure_bound")}; never compare against an incumbent model: a `bar`
  holding any of the keys "incumbent", "vs_model" or "baseline_model" is refused
- `target_effect_c`: a JSON number, cents per contract, > 0 and <= 5.0, and <= 100 - p_max -
  fee/size - slippage_c, where p_max is the top of `calibration.price_band` and fee is
  kalshi_fee_cents(p_max, size). Freeze also refuses a target above min(5, 0.5 × R_train),
  where R_train is the harness's own cents-per-contract estimate of your rule on TRAIN:
  a target above half the TRAIN edge is never frozen.
- `calibration` (required): {"price_band": [lo, hi] integer cents with 1 <= lo <= hi <= 99,
  "rho": a number in [0, 1] (the latent within-cluster correlation freeze simulates),
  "trades_per_cluster": an INTEGER >= 1}. Round measured fills per cluster to a whole
  number, never a decimal: a TRAIN mean of 3.35 is written 3, and 3.35 refuses the spec
  (CALIBRATION). Since #2672, freeze and preflight simulate each cluster's trade count
  drawn from your rule's OWN TRAIN cluster sizes (its settled TRAIN fills per cluster),
  never from this field, so `trades_per_cluster` is a declared summary only: it does not
  change the simulated design, but it must still be an integer >= 1.
- `detectable_effect`: a non-empty list of rows, each carrying ALL of {"n_clusters"
  (integer), "sd_c" (a number > 0), "alpha" (a number strictly between 0 and 1),
  "n_for_target" (integer), "date_reached" (YYYY-MM-DD), "decidable" (true or false)}; at
  least one row with "decidable": true, and every decidable row has n_clusters >= 50 and
  n_for_target >= 50. Freeze sizes n at the candidate slot's level
  alpha_i = 0.05·6/(π²·i²) (α_1 ≈ 0.03040, α_2 ≈ 0.007599), never at 0.05: a decidable
  row's `alpha` must be one of these slot levels (within 0.1% relative).
  Size every decidable row's `n_for_target` at THAT row's `alpha`, never at 0.1 or 0.05.
  The harness refuses the spec (N_FOR_TARGET_UNDERPOWERED) when any decidable row has
  `n_for_target` < n_floor, where
  n_floor = ceil(((z(1 - alpha) + z(0.80)) * sd_c / target_effect_c) ** 2):
  one-sided; z is the standard normal quantile; power 0.80; alpha = the row's slot alpha;
  sd_c = the row's `sd_c`; target_effect_c = the spec's `target_effect_c`; rounded up.
  Example: alpha 0.0304, sd_c 44.7, target_effect_c 4 gives n_floor 922 (at alpha 0.1 the
  same row would give 563, which is refused). This is a FLOOR, not the power test: freeze's
  simulated power_check, which models `rho` and your rule's TRAIN cluster sizes (not
  `trades_per_cluster`), is the binding test and can require more.
- Calendar (CALENDAR_INFEASIBLE): the operator's criterion is a forward PASS by 2027-01-11,
  so a spec that cannot reach its declared n by then is refused at the TRAIN check, before
  the red team. The arithmetic: n_floor ÷ the population's TRAIN clusters per day, counted
  from the run date, must land by 2027-01-11. Exactly: the harness takes the SMALLEST
  `n_for_target` among your decidable rows (each is at or above its n_floor) and your
  rule's TRAIN clusters per day (the matched TRAIN clusters ÷ the calendar days its TRAIN
  decisions span), and refuses when run date + ceil(n_for_target ÷ clusters per day) days
  is after 2027-01-11 (landing on 2027-01-11 passes). Prefer populations with MORE
  clusters per day: pool across many series and cities, trade both sides where a catalog
  rule allows it, use wider ask bands, and use a larger `target_effect_c` (a smaller
  n_floor) only where R_train supports it (the cap is min(5, 0.5 × R_train)).
- Calendar budget (weather): the data card's `calendar_budget` block gives `clusters` (the
  distinct `cluster_key` values of EVERY TRAIN row), `train_days` (the calendar days those
  rows' decisions span, the same denominator as above), `clusters_per_day`, `days` (from
  `from_date` to `deadline`) and `max_n` = floor(clusters × days ÷ train_days). `max_n` is
  an UPPER BOUND on the n any spec can reach by the deadline: your rule trades a subset of
  those clusters, so its own budget is about `max_n` × (your rule's matched TRAIN clusters
  ÷ `clusters`). Size before you write: (a) `target_effect_c` <= min(5, 0.5 × R_train),
  where R_train is the harness's net cents per contract of YOUR rule on TRAIN; (b) the
  calendar check above refuses (CALENDAR_INFEASIBLE) unless run date + ceil(n_for_target
  ÷ your rule's matched clusters per day) lands by the deadline, so choose the target and
  the population so every decidable row's `n_for_target` sits well under your rule's
  budget (the run date is on or after `from_date`, which only shrinks it); (c) the
  arithmetic is n_for_target ≈ ((z(1 - alpha) + z(0.80)) × sd_c ÷ target_effect_c)²,
  rounded up (the n_floor above). A spec over its budget is refused whatever its edge.
  The budget's numbers are not facts: they need no cite, and never go in prose or in
  `numbers`.
- Fill model (the harness, not the kill query), per domain. weather: the decision is made
  on one quote and fills at THAT quote's ask; the decision may use only that quote row and
  information observed at or before it; the size is one contract, because the venue's
  displayed size is not verified for weather. nfl: the decision is at kickoff −2h, and the
  fill is the ask of the next snapshot at or after it, when that snapshot's displayed size
  covers the order. Both: positions are held to settlement.
- `mechanism`, `counterparty`, `why_not_arbitraged`, `second_cell_prediction`, `falsifier`
  and the optional `rationale`: prose. Every number in these fields needs a P### or T###
  cite from this domain's cards in the SAME sentence; an uncited number voids the spec. A
  sentence ends at ".", ";", "!" or "?" followed by a space, or at a line break, so a cite
  before a ";" does not cover the clause after it. A cite that does not exist in this
  domain's cards refuses the spec too.
  A spelled-out number ("seven", "forty", "hundred", "percent") is a number too, and so is
  a number inside a word such as "high-70s".
  In prose fields, do not write counts as words ("two", "three", "either of two cases");
  rephrase without the number, or cite it.
  V1 traps. Each UNSAFE form below is refused as an uncited number unless its sentence
  holds a cite; each SAFE form passes as written. "vs." and "p.m." end a sentence, so a
  cite after them does not cover a number before them.
  UNSAFE: `2026-10-25`, `Oct 25`, `week 8`, `t-2h`, `2h before kickoff`, `kickoff-2h`,
  `3-7¢`, `41-60`, `1st`, `top-5`, `50/50`, `2x`, `zero`, `pct`, `per cent`, `one-sided`,
  `3c vs. P001`.
  SAFE: `B75.5`, `T74`, `ADR-032`, `KXNFLRECYDS`, `KXNFLRECYDS-26OCT19CHIWAS` (the EVENT
  ticker), `KXNFLRECYDS-26OCT19CHIWAS-CHICWILLIAMS18-1` (a whole MARKET ticker is an
  identifier; a number beside it still counts), `QB1`, `#2622`, `§6`, `v1.2`, `T-2h`
  (uppercase T), `3c (P001) versus`.
  Dates belong in the exempt date keys (`start`, `end`, `date_reached`), not in prose. An
  A### anomaly id is not a cite.
  The same rule applies to every prose string inside the structured objects (a
  "description", a "note", a `tail_bound` text, a `trade_rule` "legs" text, an
  `inspired_by_data_seen` "what") and to every KEY of a structured object. A JSON number
  value (not a string) inside a structured object is exempt: write parameters as numbers.
  Exempt string values, by key: inside `population`, `decision_time`, `signal`,
  `trade_rule`, `unit` and `bar`: view, filter, anchor, kind, rule_ref,
  rule_digest, logic, fee, side, price, exit, stat, cluster, zero_trade_cluster, name, test,
  start, end, date_reached, generator, parents; inside `detectable_effect`: date_reached;
  inside `provenance`: generator, parents, start, end; nothing inside `calibration` or
  `tail_bound`.
- `numbers`: list of {"value", "cite"} for every number the spec relies on; every cite is
  ONE P### or T### id string that exists in this domain's cards
- `kill_query`: ONE SELECT (or WITH ... SELECT) over the TRAIN sandbox, run in SQLite. It
  must read at least one sandbox table: weather has `wx_quotes` and `wx_verdicts`; nfl has
  `nfl_games`, `nfl_snapshots` and `nfl_results` (only your domain's tables exist). The
  input's SANDBOX SCHEMA block lists every column of each table; name no other column. Its
  result is exactly one row with an integer column `killed`: 1 = the TRAIN data falsifies
  the spec, 0 = it does not (e.g. `SELECT CASE WHEN ... THEN 1 ELSE 0 END AS killed, COUNT(DISTINCT ...) AS n_units,
  COUNT(*) AS n_rows FROM wx_quotes WHERE ...`); any other shape is refused. No `;` chaining, no comments, no
  PRAGMA/ATTACH or any write, no table-valued function. Exactly what is refused: a `;`
  anywhere but at the very end; the character pairs `--` and `/*` anywhere, string
  literals included; the words PRAGMA, ATTACH, DETACH, INSERT, UPDATE, DELETE, CREATE,
  DROP, ALTER, VACUUM, REINDEX, ANALYZE, TRUNCATE, GRANT, COPY and REPLACE INTO anywhere
  (any case, string literals included); a FROM/JOIN source that is a function call, a
  quoted string, or a [bracketed] or `backticked` name; a source that is neither a sandbox
  table nor a CTE named in the query's LEADING `WITH`; WITH RECURSIVE (the sandbox denies
  it); a query running longer than 30 seconds.
- `provenance`: {"generator", "parents", "inspired_by_data_seen": a list of
  {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "what"} date ranges you have seen (never bare
  strings; start <= end, start on or after 2020-01-01,
  end no later than the data card's train_end)}.
  `inspired_by_data_seen` lives ONLY inside `provenance`; as a top-level field it is
  refused as unknown.
- `tail_bound`: optional object
- `kill_query` result, `n_units` (required): the same one row also carries an integer
  column `n_units`, the number of distinct `unit.cluster` values among the rows the
  `killed` test reads. The spec is killed if `n_units` is missing, NULL, not an integer,
  or < 50 (the cluster floor); only at `n_units` >= 50 does `killed` decide. A filter
  that matches no TRAIN row gives `n_units` = 0, so the spec is killed, not a survivor.
- `kill_query` result, `n_rows` (required): the same one row also carries an integer
  column `n_rows`, the number of rows (one per quote the rule would trade) the `killed`
  test reads. After the kill query, the harness runs your catalog rule once on TRAIN: its
  trades must be EXACTLY `n_rows` rows over EXACTLY `n_units` distinct clusters, or the
  spec is refused (POPULATION_MISMATCH). Only then does it compute R_train, and the cap
  min(5, 0.5 × R_train) on `target_effect_c`; an R_train that is missing or <= 0 refuses
  the spec. For weather, the cluster is the sandbox column `cluster_key` (`unit.cluster`
  must be "cluster_key", and `n_units` is `COUNT(DISTINCT cluster_key)`): the data card's
  `cluster_partition` says how it was stamped (one series-day, or one region-day: cities in
  one region on one date are ONE cluster), so pooling cities in one region adds rows, not
  clusters.

Worked example: ONE complete weather spec, inside the output wrapper, that passes every rule
above as written (a test runs it through the validator and the n floor). It is a format
example, not a thesis: proposing its rule_ref with these params is refused (EXAMPLE_COPY,
at validation). Its P###/T### ids, dates and numbers come from a test packet, not from
yours: cite THIS packet's ids, size `detectable_effect` from THIS packet's facts, choose
your own rule and population, and copy the shape, never the values.

```json
{"specs": [{
 "spec_version": "hunt-spec-1",
 "name": "format-example-not-a-thesis",
 "rank": 1,
 "lens": "settlement terms",
 "domain": "weather",
 "venue_series": ["KXHIGHCHI"],
 "venue_terms_checked": ["T001"],
 "population": {"view": "wx_quotes", "filter": "threshold strikes only; side NO; NO ask exactly 13; two-sided"},
 "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
 "signal": {"kind": "rule_ref", "rule_ref": "sibyl.research.hunt_rules:tail_geometry_side",
  "params": {"side": "NO", "ask_lo_c": 13, "ask_hi_c": 13, "require_two_sided": true},
  "logic": "format only: buy NO on each two-sided threshold-strike quote whose NO ask is exactly 13c"},
 "trade_rule": {"legs": [{"side": "rule", "price": "ask"}], "size": 1, "fee": "kalshi_fee_cents(ask,size)",
  "slippage_c": 1, "exit": "settlement", "fill_mode": "size_unverified"},
 "unit": {"stat": "ratio_per_contract", "cluster": "cluster_key", "zero_trade_cluster": "excluded_and_counted"},
 "bar": {"name": "venue-net-v1", "test": "bootstrap_t", "lb_gt_c": 0},
 "target_effect_c": 3.0,
 "calibration": {"price_band": [13, 13], "rho": 0.3, "trades_per_cluster": 3},
 "detectable_effect": [{"n_clusters": 1700, "sd_c": 45.0, "alpha": 0.030396, "n_for_target": 1700,
  "date_reached": "2026-12-31", "decidable": true}],
 "mechanism": "A format illustration, not a mechanism: each prose field carries its own cite (P001).",
 "counterparty": "A format illustration: name who loses and cite the fact that says so (P002).",
 "why_not_arbitraged": "A format illustration: say why the edge survives, with a cite (P001).",
 "second_cell_prediction": "A format illustration: name an unselected cell where the same sign must appear (P002).",
 "falsifier": "A format illustration: dead if the kill query population has no row.",
 "numbers": [{"value": 0.91, "cite": "P001"}, {"value": 45.0, "cite": "P002"}],
 "kill_query": "WITH p AS (SELECT q.cluster_key AS ev FROM wx_quotes q WHERE q.ticker GLOB '*-T[0-9]*' AND 100 - q.yes_bid BETWEEN 13 AND 13 AND q.yes_bid >= 1 AND q.yes_ask <= 99 AND q.yes_ask > q.yes_bid) SELECT CASE WHEN COUNT(*) = 0 THEN 1 ELSE 0 END AS killed, COUNT(DISTINCT ev) AS n_units, COUNT(*) AS n_rows FROM p",
 "provenance": {"generator": "example", "parents": [],
  "inspired_by_data_seen": [{"start": "2026-09-07", "end": "2026-10-11", "what": "the threshold-strike NO cells (P001, P002)"}]}
}]}
```
