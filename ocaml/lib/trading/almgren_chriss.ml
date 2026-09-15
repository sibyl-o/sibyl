(** Almgren-Chriss optimal execution scheduler.

    Computes an N-step liquidation schedule that minimizes
    E[cost] + lambda * Var[cost].

    Formula: x_k = Q * sinh(kappa * (N-k) * tau) / sinh(kappa * N * tau)
    where kappa = sqrt(lambda * sigma^2 / eta), tau = 1/N.

    Degenerates to TWAP when kappa -> 0 (risk-neutral).

    Reference: Almgren & Chriss (2000), "Optimal Execution of Portfolio
    Transactions", Journal of Risk. *)

open! Core

type config =
  { risk_aversion : float       (** Lambda: risk penalty, default 1e-6 *)
  ; temporary_impact : float    (** Eta: temporary price impact, default 0.1 *)
  ; permanent_impact : float    (** Gamma: permanent price impact, default 0.01 *)
  ; volatility : float          (** Sigma: daily volatility, default 0.02 *)
  ; n_steps : int               (** Number of execution steps, default 10 *)
  ; slice_threshold : int       (** Orders above this get sliced *)
  }
[@@deriving sexp]

let default_config =
  { risk_aversion = 1e-6
  ; temporary_impact = 0.1
  ; permanent_impact = 0.01
  ; volatility = 0.02
  ; n_steps = 10
  ; slice_threshold = 10
  }

type trade_slice =
  { step : int
  ; time_fraction : float
  ; quantity : int
  ; cumulative : int
  ; remaining : int
  }
[@@deriving sexp]

(** Compute kappa = sqrt(lambda * sigma^2 / eta).
    If eta <= 0, returns 0 (TWAP). *)
let kappa config =
  if Float.(config.temporary_impact <= 0.0) then 0.0
  else
    Float.sqrt (config.risk_aversion *. config.volatility *. config.volatility
                /. config.temporary_impact)

(** Compute optimal remaining holdings x_k.
    x_k = Q * sinh(kappa * (N - k) * tau) / sinh(kappa * N * tau)

    For numerical stability when kappa is large, we use the identity
    sinh(a)/sinh(b) = exp(a-b) * (1 - exp(-2a)) / (1 - exp(-2b))
    which for a < b simplifies to ~exp(a-b) when b is large.
    When kappa is extremely large, we degenerate to "liquidate immediately". *)
let holdings config ~total_quantity ~n_steps =
  let q = Float.of_int total_quantity in
  let k = kappa config in
  let tau = 1.0 /. Float.of_int n_steps in
  let n_f = Float.of_int n_steps in
  let denom_arg = k *. n_f *. tau in
  Array.init (n_steps + 1) ~f:(fun i ->
    if Float.(k < 1e-12) then
      (* TWAP: linear decay when risk_aversion ~ 0 *)
      q *. (1.0 -. Float.of_int i /. n_f)
    else
      let numer_arg = k *. Float.of_int (n_steps - i) *. tau in
      if Float.(denom_arg > 500.0) then
        (* sinh overflows; use exp(numer - denom) approximation *)
        q *. Float.exp (numer_arg -. denom_arg)
      else
        q *. Float.sinh numer_arg /. Float.sinh denom_arg)

(** Generate execution schedule. *)
let schedule config ~total_quantity ?(n_steps = config.n_steps) () =
  if total_quantity <= 0 || n_steps <= 0 then []
  else
    let x = holdings config ~total_quantity ~n_steps in
    (* Round cumulative executed quantity, then difference it. Rounding each
       trade independently and putting the residual in the last slice can
       oversell before the horizon and leave a negative final slice. *)
    let previous = ref 0 in
    let int_trades = Array.init n_steps ~f:(fun i ->
      let cumulative =
        if i = n_steps - 1 then total_quantity
        else
          Float.to_int (Float.round_nearest (Float.of_int total_quantity -. x.(i + 1)))
          |> Int.max !previous |> Int.min total_quantity
      in
      let quantity = cumulative - !previous in
      previous := cumulative;
      quantity)
    in
    (* Build slices *)
    let cumulative = ref 0 in
    Array.to_list (Array.mapi int_trades ~f:(fun i qty ->
      cumulative := !cumulative + qty;
      { step = i
      ; time_fraction = Float.of_int (i + 1) /. Float.of_int n_steps
      ; quantity = qty
      ; cumulative = !cumulative
      ; remaining = total_quantity - !cumulative
      }))

(** Expected execution cost under TWAP (uniform schedule) approximation.
    For the actual optimal schedule cost, sum n_k^2 from [schedule]. *)
let expected_cost config ~total_quantity =
  let q = Float.of_int total_quantity in
  let n = Float.of_int config.n_steps in
  let gamma = config.permanent_impact in
  let eta = config.temporary_impact in
  (* Permanent: gamma * Q^2 / 2 *)
  let perm = gamma *. q *. q /. 2.0 in
  (* Temporary: eta * sum(n_k^2) / tau ~ eta * Q^2 / N for TWAP *)
  let temp = eta *. q *. q /. n in
  perm +. temp

(** Cost variance under TWAP approximation (sigma^2 * Q^2 * T / N). *)
let cost_variance config ~total_quantity =
  let q = Float.of_int total_quantity in
  let n = Float.of_int config.n_steps in
  let sigma = config.volatility in
  sigma *. sigma *. q *. q /. n
