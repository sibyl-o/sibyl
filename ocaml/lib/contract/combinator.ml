(** Algebraic contract combinators (Peyton Jones & Eber 2000).

    Compositional DSL for exotic option payoffs. Base contracts are
    combined with algebraic operators to build complex payoff structures.

    Examples:
    - European call: [when_ (at expiry) (scale (obs "spot" -. strike) (one USD))]
    - Barrier: [cond (obs "spot" >. barrier) zero (european_call ...)]
    - Asian: averages over multiple observation dates

    Reference: Peyton Jones, S. & Eber, J.-M. (2000, 2003).
    "Composing Contracts: An Adventure in Financial Engineering." *)

open! Core

(** {1 Observable types} *)

(** Market quantities that contracts depend on. *)
type observable =
  | Const of float                (** Constant value *)
  | Spot of string                (** Asset spot price *)
  | Rate of string                (** Interest rate *)
  | BinOp of bin_op * observable * observable  (** Binary operation *)

(** Binary operation on observables — separated to enable structural
    comparison (function values are not comparable). *)
and bin_op =
  | Add
  | Sub
  | Mul
  | Div
  | Max
  | Min

(** {1 Boolean observables} *)

(** Conditional triggers for contract activation. *)
type obs_bool =
  | At of float                   (** True at time t *)
  | Before of float               (** True before time t *)
  | Above of observable * float   (** obs > level *)
  | Below of observable * float   (** obs < level *)
  | And_obs of obs_bool * obs_bool
  | Or_obs of obs_bool * obs_bool
  | Not_obs of obs_bool

(** {1 Currency} *)

type currency =
  | USD
  | EUR
  | BTC
  | ETH

(** {1 Core contract type} *)

(** Algebraic data type for payoff composition. *)
type contract =
  | Zero                              (** Worthless contract *)
  | One of currency                   (** Pay one unit of currency *)
  | Give of contract                  (** Reverse: seller's perspective *)
  | And_ of contract * contract       (** Both contracts *)
  | Or_ of contract * contract        (** Better of two (chooser) *)
  | Cond of obs_bool * contract * contract  (** Conditional *)
  | Scale of observable * contract    (** Scale payoff by observable *)
  | When of obs_bool * contract       (** Acquire when condition met *)
  | Anytime of obs_bool * contract    (** Exercise anytime condition holds *)

(** {1 Binary operation evaluation} *)

let eval_bin_op (op : bin_op) (a : float) (b : float) : float =
  match op with
  | Add -> a +. b
  | Sub -> a -. b
  | Mul -> a *. b
  | Div -> if Float.(b = 0.0) then 0.0 else a /. b
  | Max -> Float.max a b
  | Min -> Float.min a b

(** {1 Observable constructors} *)

let const v = Const v
let spot asset = Spot asset
let rate name = Rate name
let obs_add a b = BinOp (Add, a, b)
let obs_sub a b = BinOp (Sub, a, b)
let obs_mul a b = BinOp (Mul, a, b)
let obs_div a b = BinOp (Div, a, b)
let obs_max a b = BinOp (Max, a, b)
let obs_min a b = BinOp (Min, a, b)

(** {1 Boolean observable constructors} *)

let at t = At t
let before t = Before t
let above obs level = Above (obs, level)
let below obs level = Below (obs, level)
let and_obs a b = And_obs (a, b)
let or_obs a b = Or_obs (a, b)
let not_obs a = Not_obs a

(** {1 Contract constructors} *)

let zero = Zero
let one c = One c
let give c = Give c
let and_c a b = And_ (a, b)
let or_c a b = Or_ (a, b)
let cond p c1 c2 = Cond (p, c1, c2)
let scale obs c = Scale (obs, c)
let when_ p c = When (p, c)
let anytime p c = Anytime (p, c)

(** {1 Smart constructors for common exotic types} *)

let european_call ~strike ~expiry ~asset =
  When
    ( At expiry
    , Scale
        ( BinOp (Max, BinOp (Sub, Spot asset, Const strike), Const 0.0)
        , One USD ) )

let european_put ~strike ~expiry ~asset =
  When
    ( At expiry
    , Scale
        ( BinOp (Max, BinOp (Sub, Const strike, Spot asset), Const 0.0)
        , One USD ) )

let barrier_call ~strike ~expiry ~barrier ~barrier_type ~asset =
  let vanilla =
    Scale
      ( BinOp (Max, BinOp (Sub, Spot asset, Const strike), Const 0.0)
      , One USD )
  in
  let barrier_cond =
    match barrier_type with
    | `Up_and_out -> Not_obs (Above (Spot asset, barrier))
    | `Down_and_out -> Not_obs (Below (Spot asset, barrier))
    | `Up_and_in -> Above (Spot asset, barrier)
    | `Down_and_in -> Below (Spot asset, barrier)
  in
  When (At expiry, Cond (barrier_cond, vanilla, Zero))

let asian_option ~strike ~dates ~asset ~option_type =
  (* Average-price option: payoff = max(avg(S) - K, 0) for call.
     We represent this as a scaled contract where the observable
     computes the average over observation dates at evaluation time.
     The evaluator handles the averaging over the path. *)
  let n = Float.of_int (List.length dates) in
  let avg_obs =
    List.fold dates ~init:(Const 0.0) ~f:(fun acc _date ->
      BinOp (Add, acc, Spot asset))
    |> fun sum -> BinOp (Div, sum, Const n)
  in
  let payoff_obs =
    match option_type with
    | `Call -> BinOp (Max, BinOp (Sub, avg_obs, Const strike), Const 0.0)
    | `Put -> BinOp (Max, BinOp (Sub, Const strike, avg_obs), Const 0.0)
  in
  let last_date =
    List.fold dates ~init:0.0 ~f:(fun acc d -> Float.max acc d)
  in
  When (At last_date, Scale (payoff_obs, One USD))

let lookback_option ~dates ~asset =
  (* Lookback option: payoff = max(S over dates) - S_final.
     Path-dependent — the evaluator walks the path. *)
  let max_obs =
    List.fold dates ~init:(Const Float.neg_infinity) ~f:(fun acc _date ->
      BinOp (Max, acc, Spot asset))
  in
  let last_date =
    List.fold dates ~init:0.0 ~f:(fun acc d -> Float.max acc d)
  in
  When
    ( At last_date
    , Scale
        ( BinOp (Max, BinOp (Sub, max_obs, Spot asset), Const 0.0)
        , One USD ) )

let autocallable ~coupon ~barriers ~dates ~asset =
  (* Autocallable note: at each observation date, if spot > barrier,
     pay coupon and terminate (knock out). Otherwise continue.
     Builds a chain of conditionals. *)
  let rec build bs ds =
    match bs, ds with
    | [], _ | _, [] -> Zero
    | barrier :: rest_b, date :: rest_d ->
      Cond
        ( And_obs (At date, Above (Spot asset, barrier))
        , Scale (Const coupon, One USD)   (* knocked out — pay coupon *)
        , build rest_b rest_d )           (* continue to next date *)
  in
  build barriers dates

let digital_option ~strike ~expiry ~payout ~asset ~option_type =
  let cond =
    match option_type with
    | `Call -> Above (Spot asset, strike)
    | `Put -> Below (Spot asset, strike)
  in
  When (At expiry, Cond (cond, Scale (Const payout, One USD), Zero))

(** {1 Evaluation helpers} *)

(** Evaluate an observable given a spot lookup function.
    The lookup function maps asset names to their current spot price. *)
let rec evaluate_observable (obs : observable) (lookup : string -> float) : float =
  match obs with
  | Const v -> v
  | Spot asset -> lookup asset
  | Rate name -> lookup name
  | BinOp (op, a, b) ->
    let va = evaluate_observable a lookup in
    let vb = evaluate_observable b lookup in
    eval_bin_op op va vb

(** Evaluate a boolean observable at time t with spot lookup. *)
let rec evaluate_obs_bool (cond : obs_bool) (t : float) (lookup : string -> float) : bool =
  match cond with
  | At t0 -> Float.(Float.abs (t -. t0) < 1e-10)
  | Before t0 -> Float.(t < t0)
  | Above (obs, level) -> Float.(evaluate_observable obs lookup > level)
  | Below (obs, level) -> Float.(evaluate_observable obs lookup < level)
  | And_obs (a, b) -> evaluate_obs_bool a t lookup && evaluate_obs_bool b t lookup
  | Or_obs (a, b) -> evaluate_obs_bool a t lookup || evaluate_obs_bool b t lookup
  | Not_obs a -> not (evaluate_obs_bool a t lookup)

(** Evaluate terminal payoff of a contract (for European-style).
    Does not handle path-dependent contracts — use Monte Carlo for those.
    [t] is the current time, [lookup] maps asset names to spot prices. *)
let rec payoff_at_maturity (c : contract) (t : float) (lookup : string -> float) : float =
  match c with
  | Zero -> 0.0
  | One _ -> 1.0
  | Give inner -> Float.neg (payoff_at_maturity inner t lookup)
  | And_ (a, b) ->
    payoff_at_maturity a t lookup +. payoff_at_maturity b t lookup
  | Or_ (a, b) ->
    Float.max (payoff_at_maturity a t lookup) (payoff_at_maturity b t lookup)
  | Cond (cond, c1, c2) ->
    if evaluate_obs_bool cond t lookup
    then payoff_at_maturity c1 t lookup
    else payoff_at_maturity c2 t lookup
  | Scale (obs, inner) ->
    evaluate_observable obs lookup *. payoff_at_maturity inner t lookup
  | When (cond, inner) ->
    if evaluate_obs_bool cond t lookup
    then payoff_at_maturity inner t lookup
    else 0.0
  | Anytime (cond, inner) ->
    (* For terminal evaluation, treat like When *)
    if evaluate_obs_bool cond t lookup
    then payoff_at_maturity inner t lookup
    else 0.0

(** Count the number of observation dates encoded in an Asian-style
    sum-of-spots observable. Used by the path evaluator to determine
    how many path points to average. *)
let rec count_spot_refs (obs : observable) : int =
  match obs with
  | Const _ -> 0
  | Spot _ -> 1
  | Rate _ -> 0
  | BinOp (_, a, b) -> count_spot_refs a + count_spot_refs b
