# Brain control and evidence correctness

The pipeline audit found positional equity-level correlation, invented regime
agreement, ignored confirmation settings, and pause/reload writes without an
effective consumer. The user authorized continuing these corrections as drafts.

## Contracts

- Correlate simple NAV returns only over identical timestamp intervals, using
  positive finite NAV. Missing/duplicate/invalid timestamps cannot create pairs.
  Require at least three matched nonconstant returns; missing evidence is null,
  not zero correlation. A kill switch is not a market regime.
- Reject configured confirmation-required autonomous actions. No approval token
  embedded in an LLM-generated action can authorize itself.
- Queue refits under the existing state lock; failed/malformed actions cannot
  report success. Dry runs validate action type without mutations.
- Domain supervisory pause is separate from the risk kill switch. Persist a
  versioned domain request atomically, consume it before submission (including
  requotes/retries), cancel matching resting orders, and acknowledge the applied
  revision per process. Resume releases only this control. Persistence reports
  requested, never evidence that every daemon has applied it.
- Supervisor promotions must use the established domain promotion gates. A
  registry transition, a requested service restart, and a confirmed loaded model
  are distinct outcomes. SIGUSR1 only reloads mutable config and cannot be used
  as evidence that model weights changed.
- No live operations, historical rewrites, model retraining, or main merges.

## Validation

Red-to-green regressions cover non-overlapping calendars, matched interval
returns, absent regimes, self-claimed confirmation, action errors, concurrent
state writes, domain pause isolation, risk-latch preservation, cancellation
failure, and honest promotion/restart outcomes. Real files and executor flows
are used with fake venue ports. Run architect/supervisor/executor suites and
cross-branch integration before publishing a draft.
