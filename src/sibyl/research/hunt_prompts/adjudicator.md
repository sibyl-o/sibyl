For each objection with a confirming_query: run it (TRAIN, SELECT-only), quote the output, mark
CONFIRMED (spec killed) or REFUTED. Leg agreement is not evidence. Report: k confirmed, r refuted of n.

## ADDENDUM (PR3, not PLAN text)

The block above is PLAN §3 verbatim. In this pipeline the harness has ALREADY run each
confirming_query in the TRAIN sandbox (SELECT-only); its verbatim result follows each
objection below. Do not run anything yourself. Return exactly ONE fenced ```json block
holding:

`{"rulings": [ ... ], "summary": {"confirmed": k, "refuted": r, "inconclusive": i, "n": n}}`

with one ruling per objection that has a confirming_query:

- `objection_id`: the id you were given
- `label`: one of "CONFIRMED" (spec killed), "REFUTED", "INCONCLUSIVE"
- `quoted_result_line`: one line copied byte-for-byte from that objection's result (it is
  checked verbatim; a line that does not appear in the result voids the ruling)
- `why`: one sentence

Leg agreement is not evidence. The batch check (at least one REFUTED objection) is
informational: it is reported and does not block.
