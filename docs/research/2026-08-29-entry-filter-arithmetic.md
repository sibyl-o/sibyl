# Entry-filter arithmetic — the filter does not work, because the edge is not real

**2026-08-29. Measured. Zero model calls.**

Yesterday's conclusion was that the crypto book pays 1.93x its gross profit in
fees and that the fix is an entry filter: only take trades whose edge clears the
1-2 percentage-point structural fee floor. **That fix does not work.** This is
the arithmetic, including the part that refutes it.

## 1. The unit economics are unambiguous

    paper book (data/paper_crypto_state.json), lifetime:
      initial            1,000,000c      realized P&L   -503,253c   (-50.3%)
      cumulative fees    1,045,480c      GROSS          +542,227c
      14,841 trades, 2,867 winners (19.3%)

    paper_ledger_events, crypto fills 2026-08-05..08-29:
      166,772 contracts, 203,521c fees   ->   1.22c per contract

    gross per contract  ~0.63c        fee per contract  ~1.22c

**The average contract earns 0.63c of gross edge and pays 1.22c to get it.** The
structural floor derived earlier — 1-2pp of probability edge required — is
correct, and the realized edge is about half of it.

## 2. But claimed edge does not predict realized outcome

Over the 23,601 non-`record_only` rows carrying a model probability, a market
price and a settled P&L:

    corr(|model - market|, realized net)  =  0.0065

Bucketed, it does not even trend:

    claimed edge   n      avg fee   avg gross   avg NET
     0- 5pp      3,329     1.34      11.77      +10.43   <- lowest edge, best net
     5-10        1,402     1.36      -3.35       -4.71
    10-15        1,353     1.42     -15.75      -17.17   <- worst
    15-20        1,152     1.83      17.27      +15.44
    30-35          918     1.96      22.19      +20.23
    45-50        1,832     1.84      -5.90       -7.73
    60+          5,717     1.50      12.98      +11.47

## 3. So no threshold helps — every one tested is worse

Keeping only rows at or above a claimed-edge threshold:

    threshold   kept      % kept   total net    net/row
        0     23,601      100.0    +104,541c     4.43
        2     21,279       90.2     +75,469c     3.55
        5     20,272       85.9     +69,807c     3.44
       10     18,870       80.0     +76,409c     4.05
       15     17,517       74.2     +99,640c     5.69
       20     16,365       69.3     +81,854c     5.00
       30     14,391       61.0     +74,414c     5.17
       40     12,251       51.9     +42,224c     3.45
       50      9,161       38.8     +61,990c     6.77

**Taking everything beats every filter.** Net/row rises slightly at high
thresholds, but total net falls — you discard more good trades than bad ones.

## 4. What this actually means

The problem is not that the system takes too many marginal trades. It is that
**the model cannot rank its own opportunities.** A claimed 40-point edge is not
more likely to pay than a claimed 1-point edge. Filtering on a signal that
carries no information cannot improve anything, and mostly just shrinks the book.

That is a deeper failure than a threshold, and it is consistent with the two
other findings on this model: it loses to a constant base-rate predictor
(skill -0.0577), and its bracket ladder is model-INDEPENDENT — two registered
identities emit bit-identical forecasts (p50 |delta| = 0.0 over 79,996 pairs).
A ladder computed from live spot and live realised vol, with no learned
component, has no reason to rank opportunities well, and it does not.

## 5. The caveat that matters most

These 23,601 rows are all pre-2026-07-15 — the era before commit d296a135
relabelled every crypto row `record_only`. **That era was PROFITABLE: +104,541c.**
The book's -503,253c lifetime loss was accumulated AFTER, during the era in
which 98% of rows carry a NULL market price and edge-vs-outcome is therefore
unmeasurable.

**The era that lost the money is the era we cannot measure.** Any conclusion
here describes the profitable half of the history and is extrapolated to the
losing half only by assumption.

## 6. Consequences

* **The entry filter is withdrawn** as a proposal. It was mine, from yesterday,
  and the data refutes it.
* **Restoring measurability comes first.** Until the decision path stamps a
  market price on crypto rows, the losing era stays invisible and no filter,
  threshold or model change can be evaluated against it.
* **A better threshold is not the lever.** A signal that ranks opportunities is,
  and the current ladder structurally cannot be one.
