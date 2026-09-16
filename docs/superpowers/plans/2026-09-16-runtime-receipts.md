# Runtime receipts implementation plan

1. Reproduce missing real-daemon receipt and per-PID acknowledgment limitations.
2. Add process census + strict receipt reader with filesystem regression tests.
3. Wire receipt start/heartbeat/stop and per-book control observation into
   LiveTrader. Exercise real start/stop and real cancellation outcomes.
4. Add read-only inventory/control summaries to SupervisorWatcher and Architect.
5. Capture exact loaded base artifact inputs, distinguish requested model labels,
   document coverage and refusal behavior. Add artifact replacement regressions.
6. Run focused tests and `just pre-push` against e6d16f7. Obtain independent review,
   update audit evidence and commit. Parent coordinates draft PR; no push here.
