# Exotic Option Framework (Contract Combinators DSL)

## Summary
A type-safe domain-specific language for representing arbitrary financial contract payoffs as algebraic combinators. Based on Peyton Jones & Eber's "Composing Contracts" — the foundational paper on functional approaches to financial engineering, commercialized by LexiFi (the only production derivatives platform built in OCaml).

## Key Papers
- **Peyton Jones & Eber 2000** — "Composing Contracts: An Adventure in Financial Engineering" — https://www.microsoft.com/en-us/research/publication/composing-contracts-an-adventure-in-financial-engineering/
  - Primitive combinators: `zero`, `one(c)`, `give`, `and_`, `or_`, `cond`, `scale`, `when`, `anytime`
  - Any financial contract is a composition of these 9 primitives
  - A European call: `when(at T) (scale (max(obs("spot") - K, 0)) (one USD))`
  - An American put: `anytime(before T) (scale (max(K - obs("spot"), 0)) (one USD))`
  - Barriers, Asians, autocallables all compose from the same building blocks

- **Peyton Jones & Eber 2003** — "How to Write a Financial Contract"
  - Extended tutorial with implementation guidance
  - Observable processes, acquisition semantics, cash flow generation
  - Valuation by backward induction on the combinator tree

## Why It Works for Sibyl-DX
The current OCaml contract types are flat enums (`Call | Put`). This limits the engine to vanilla European/American options. A combinator DSL would let Sibyl-DX represent:
- **Barrier options**: `when(cond (obs("spot") > H) zero) (european_call K T)` — knock-out
- **Asian options**: `scale (avg(obs("spot"), dates)) (one USD)` — average price
- **Autocallables**: `or_(early_redemption, coupon_payment)` — structured products
- **Binary/digital options**: Already what Kalshi trades! `when(at T) (cond (obs("spot") > K) (scale 1 (one USD)) zero)`

This is a perfect fit for OCaml's algebraic data types and pattern matching.

## OCaml Implementation Notes
- **Type safety**: Invalid contract combinations become compile-time errors. `give(give(c)) = c` is an algebraic identity the compiler can verify.
- **Pricing by recursion**: The combinator tree is priced by structural recursion — each combinator has a pricing rule that composes with sub-contract prices.
- **Greeks by AD**: Automatic differentiation over the combinator tree gives Greeks for free. OCaml has several AD libraries (e.g., `owl-ad`).
- **LexiFi precedent**: LexiFi built a commercial derivatives platform (MLFi) on exactly this approach. They are a major sponsor of the OCaml ecosystem.

## Implementation Sketch
```ocaml
(* Contract combinator type *)
type currency = USD | EUR | BTC | ETH

type observable =
  | Spot of string               (* asset spot price *)
  | Rate of string               (* interest rate *)
  | Vol of string                (* implied vol *)
  | Const of float               (* constant *)

type contract =
  | Zero                         (* worthless contract *)
  | One of currency              (* receive 1 unit of currency *)
  | Give of contract             (* reverse: receive ↔ pay *)
  | And of contract * contract   (* both contracts *)
  | Or of contract * contract    (* choose better of two *)
  | Cond of obs_bool * contract * contract  (* conditional *)
  | Scale of observable * contract          (* scale by observable *)
  | When of obs_bool * contract             (* acquire when condition holds *)
  | Anytime of obs_bool * contract          (* acquire at any time condition holds *)

and obs_bool =
  | At of float                  (* at time t *)
  | Before of float              (* before time t *)
  | After of float               (* after time t *)
  | Above of observable * float  (* observable > threshold *)
  | Below of observable * float  (* observable < threshold *)
  | And_cond of obs_bool * obs_bool
  | Or_cond of obs_bool * obs_bool
  | Not_cond of obs_bool

(* Example: European call *)
let european_call ~strike ~expiry ~asset =
  When (At expiry,
    Scale (Const (Float.max (Spot asset -. strike) 0.0),
      One USD))

(* Example: Up-and-out barrier call *)
let barrier_call ~strike ~expiry ~barrier ~asset =
  When (And_cond (At expiry, Not_cond (Above (Spot asset, barrier))),
    Scale (Const (Float.max (Spot asset -. strike) 0.0),
      One USD))

(* Pricing by structural recursion *)
let rec price ~model ~t = function
  | Zero -> 0.0
  | One _ -> 1.0
  | Give c -> -. (price ~model ~t c)
  | And (c1, c2) -> price ~model ~t c1 +. price ~model ~t c2
  | Scale (obs, c) -> eval_obs ~model ~t obs *. price ~model ~t c
  | When (cond, c) -> discount ~model ~t (eval_time cond) *. price ~model ~t c
  | ...
```

## Effort: High
- New files: `ocaml/lib/contract/combinator.ml` (~200 lines for types + constructors), `ocaml/lib/pricing/exotic.ml` (~300 lines for MC pricer + backward induction)
- Modify: `ocaml/lib/contract/greeks.ml` — add bump-and-reprice for combinators
- Depends on: `american-option-pricing` (for `Anytime` combinator evaluation)

## Expected Impact
- Unified representation for all derivative types (vanilla, barrier, Asian, digital, structured)
- Type-safe: invalid contracts are compile-time errors
- Extensible: new product types = new combinator compositions, no new code
- Positions Sibyl-DX alongside LexiFi as a serious OCaml derivatives system
- Enables automated hedge construction: the combinator tree determines which Greeks are relevant

## Industry Reference
- **LexiFi** (https://www.lexifi.com/) — the commercial OCaml derivatives platform. Founded by Jean-Marc Eber (co-author of the paper). Uses a refined version of this combinator approach for structuring, pricing, and lifecycle management of OTC derivatives.
