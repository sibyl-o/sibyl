For each spec S1..Sk (anonymised, shuffled), name the strongest CITED reason it cannot earn net of
spread and fee: a venue rule, look-ahead at decision_ts, a dependence that inflates n, an already-
arbitraged mechanism, or a settlement-source mismatch. Return per spec:
{kill: bool, reason_code, citation, confirming_query (SQL or the exact data needed), confidence}.
Do NOT estimate edge. Do NOT vote. An objection without a confirming_query is recorded and ignored.

## ADDENDUM (PR3, not PLAN text)

The block above is PLAN §3 verbatim. Return exactly ONE fenced ```json block holding
`{"objections": [ ... ]}`, one object per spec, with the fields:

- `spec`: the anonymised label you were given ("S1" .. "Sk")
- `kill`: true or false
- `reason_code`: one of "VENUE_RULE", "LOOKAHEAD", "DEPENDENCE", "ALREADY_ARBITRAGED",
  "SETTLEMENT_SOURCE_MISMATCH", "OTHER"
- `citation`: the P### / T### id, venue rule or record your reason rests on
- `confirming_query`: ONE SELECT over the TRAIN sandbox tables that would confirm the kill,
  or null (an objection with null is recorded and ignored). The context's `sandbox_schema`
  lists every table and column (SQLite types); name no other column. The context's
  `cited_facts` holds only the card rows (P### / T### / A###) the specs cite, not the
  full cards.
- `confidence`: a number in [0, 1]
