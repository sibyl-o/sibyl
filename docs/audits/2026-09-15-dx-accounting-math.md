# OCaml strategy and accounting mathematics audit — 2026-09-15

## Scope and evidence

Source audit at `233af9fd9ba87e28c12ded84d783bde53f34a8e5`; this fix branch
starts at `4213fe4cd`, which has identical OCaml source. Findings concern
repository-reachable behavior, not the state of any deployed daemon.
No broker calls, service changes, or deployment were performed.

`ocaml/test/test_accounting_math.ml` exercises actual OCaml modules, including
a full `Trader.Make(Paper).run_strategy_cycle`. The initial regression run had
12 expected failures and one passing partial-close control. The patched run
passed all 13; two additional direction/scaling controls and a vol-arb
multiplier regression were added afterward. The vol-arb regression failed
with one hedge share versus 51 before its correction.
The SVI correction is checked against a central finite difference, independently
of the implemented derivative.

## Fixed findings

| Priority | Source at audit baseline | Counterexample and correction |
|---|---|---|
| P1 | `lib/exchange/paper.ml:53-76,120`; `lib/exchange/backtest.ml:144-172,189` | Simulators debit opening cash but add only unrealized gain to NAV. They also omit contract multipliers in cash/PnL. Two equity option contracts bought at 100c from 100000c cash produced 99800c cash; correct cash is 80000c and unchanged NAV is 100000c. At a 150c mark, NAV is 110000c. Use `cash + signed quantity × multiplier × mark`, and include multiplier in cash and unrealized PnL. |
| P1 | `lib/trading/trader.ml:992-994` | Closing one equity option bought at 100c for 200c records 100c realized gain; correct gain is 10000c. Extract gross realized close PnL to `Pnl_tracker.realized_on_fill`, applying closed quantity, direction and multiplier. A reversal realizes only the pre-existing quantity. |
| P1 | `lib/trading/portfolio.ml:65-72` | The generic per-unit gamma cap clips a valid $1 ATM option's gamma from about 6.95/share to 0.1/share. One 100-share contract then reports gamma 10 instead of about 695, avoiding the gamma-50 risk gate. Keep finite BS Greeks intact; bounds remain diagnostic. Nonfinite outputs are converted to the same zero fallback used for invalid BS parameters, preventing NaN propagation. This fallback does not claim the missing risk is safe. |
| P1 when selected | `lib/trading/delta_hedge.ml:160-161` | Sticky-moneyness multiplies already signed, quantity-scaled portfolio Greeks by quantity again. Short five futures emits SELL 25 rather than BUY 5. Remove the second quantity multiplication for options and futures. |
| P2 | `lib/trading/delta_hedge.ml:76` | SVI stores total variance `w=σ²τ`; therefore `dσ/dS=-w'(k)/(2σSτ)`. The omitted τ changes the sample adjusted delta at τ=0.1 from the correct 0.532274861 to 0.503227486. Include τ. |
| P1 for multiplier >1 | `lib/trading/delta_hedge.ml:172`; `lib/trading/deep_hedger.ml:194` | Portfolio delta includes the future multiplier but analytical sizing treats it as lots. One multiplier-50 future generates SELL 50 instead of SELL 1. Convert underlying-unit delta to hedge-contract lots before rounding and applying the order cap. Invalid/nonpositive multipliers emit no hedge. Applies to Deep_hedger's analytical fallback, not its learned target semantics. |
| P2 | `lib/trading/portfolio.ml:132-133`; simulator average-cost updates | Long one at 10000c then sell two at 12000c leaves short one with stale basis 10000c. The residual starts at 12000c. Preserve basis for partial reductions, reset on reversals; Paper also resets when reopening a flat position. |
| P1 | `lib/trading/csp_strategy.ml:328-329` | Three short put contracts report delta -25. The existing -0.25 long-put approximation implies +75 shares for three short puts. Reverse the sign and sum actual contracts rather than counting tickers. These remain approximate Greeks. |
| P2 | `lib/trading/covered_call_strategy.ml:300-301` | A 300c premium on one 100-share call is $300. Its existing premium/30 daily-theta approximation returns 1000 as dollars/day, but should return $10/day. Convert premium cents to dollars before dividing by days. The approximation itself is retained. |
| P1 on equity-option use | `lib/trading/vol_arb.ml:292-296,321-325` | Entry hedge omits option multiplier. An ATM $100 call priced at $1 has delta 0.505, so one 100-share contract needs 51 hedge shares, not one. Apply option multiplier, then convert to hedge lots (two lots if the hedge multiplier is 50). Actual signal-generation regression verifies both cases. |

### Reachability

- `Trader.Make` updates realized PnL in ordinary strategy execution. Paper and
  Backtest expose the exchange interface used by trading and backtesting.
- Portfolio aggregation is used by Delta_hedge and Deep_hedger and their risk
  reporting. The preserved gamma therefore reaches the existing Greeks gate.
- `main.ml` constructs delta and deep hedge strategies. Current CLI builders
  hardcode `BS_delta`; sticky-moneyness bugs are reachable through the public
  library API, not selected by those CLI builders.
- Current CLI hedge parsers commonly construct multiplier-1 futures/shares;
  multiplier>1 sizing is covered at the public strategy API boundary.
- CSP and covered-call strategies are CLI-selectable and included in the
  options composite. The patch makes no assertion that either is deployed.

## Confirmed concerns left for separate fixes

1. **P1 — coordinator mixes raw and dollar Greeks.**
   `portfolio_greeks_coordinator.ml:aggregate` sums strategy outputs in raw
   share-delta/price-derivative units. `estimate_signal_greeks` produces dollar
   delta, cash gamma and per-1%-vol vega, which `would_breach` adds to those raw
   totals. `delta_hedge_signal` divides raw share delta by hedge price again.
   An actual-module probe with 600 shares delta at $100 emits six shares,
   where 600 shares would offset the book. `main.ml`'s `options_composite`
   uses these paths. A coherent fix needs per-underlying prices and a typed
   convention across strategy outputs, gate inputs, and hedge construction;
   scalar aggregate raw delta cannot be converted for a multi-asset book.
   This patch does not normalize this interface.
2. **P1 — fractional-strike identity collision.**
   `Instrument.instrument_to_string` formats `strike_cents / 100`, truncating
   fractional dollars. $100 and $100.50 options can share a key, even though
   the Alpaca parser preserves both strikes. Portfolio and simulated exchange
   maps and trader pre-position lookup use this string. A correction must
   separate stable unique instrument identity from display/legacy IPC strings.
   Actual compiled baseline reproduction, using SPY calls expiring 2026-12-18,
   multiplier 100 and Alpaca venue:

   ```text
   instrument_to_string(strike_cents=10000) = SPY-20261218-100-C
   instrument_to_string(strike_cents=10050) = SPY-20261218-100-C
   Portfolio.from_positions [long 1 at strike 10000]
   |> apply_fill(Buy 1 at strike 10050)
   actual: one position, quantity 2, original strike retained
   expected: two distinct positions, quantity 1 each
   ```

   This is P1 because distinct payoff/risk exposures and cost bases collapse,
   not merely a display issue. Checkpoint/map/IPC consumers may persist the
   current keys: changing this function globally needs compatibility and
   migration handling, including already-collided state that cannot be
   reconstructed from its key alone.
3. **Learned hedger semantics need a separate cross-language review.**
   `Deep_hedger.nn_on_tick` compares a target described as lots with total
   portfolio delta, including options. Training target semantics and
   multiplier handling were not resolved in this patch.
4. **Invalid-data fallback remains a policy gap.** Portfolio's historical
   fallback returns zero Greeks on pricing errors. This patch also contains
   nonfinite outputs there; zero is not a measured exposure. A future design
   should propagate an explicit unavailable-risk status through the gate.

## Checked and limited areas

- Portfolio's ordinary option/future Greeks correctly include signed quantity
  and multiplier before aggregation; ordinary `net_delta` is not double-counted.
- Daily PnL attribution's trader caller passes already aggregated Greeks and a
  synthetic quantity of one: its default factor 100 performs dollars-to-cents
  conversion there. The apparent multiplier omission is not an error in this
  caller. Its public function documentation remains ambiguous for raw options.
- Black-Scholes vega is per absolute volatility unit and theta is dollars/day;
  these conventions underpin the finite-difference and theta regressions.
- Edge harvester's binary Kelly expression algebraically equals
  `(model_probability-price)/(1-price)` and its short-side capital sizing uses
  `100-yes_bid`; no arithmetic defect was confirmed in those expressions.
- Simulator fixes retain the existing fully funded cash/marked-position model.
  They do not model exchange futures margin, variation settlement, funding,
  fees, or fractional contract quantities.

## Reproduction

```sh
cd ocaml
DEVELOPER_DIR=/Library/Developer/CommandLineTools \
LIBRARY_PATH=/opt/homebrew/opt/openssl@3/lib:/opt/homebrew/opt/libffi/lib \
dune exec -j 2 test/test_accounting_math.exe
```

Final targeted verification: all 16 audit invariants, 217 existing tests across
14 related suites, and the 10-test vol-arb suite pass (243 tests total).
`git diff --check` also passes. This is scoped verification, not a claim that
the full repository suite was run in this worktree.

The compiler may report stale Homebrew Cellar search-directory warnings;
the `LIBRARY_PATH` entries resolve the installed libraries.
