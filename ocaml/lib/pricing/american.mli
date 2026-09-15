(** Non-dividend American-call pricing with exact European reduction for
    nonnegative rates and a CRR tree for negative rates. *)

type params =
  { spot : float
  ; strike : float
  ; tte : float (** years *)
  ; vol : float
  ; rate : float
  }

type result =
  { european_price : float
  ; american_price : float
  ; early_exercise_premium : float
  ; critical_price : float
  }
[@@deriving sexp]

type error =
  | Non_positive_spot
  | Non_positive_strike
  | Tree_not_converged
[@@deriving sexp]

(** Non-dividend American call. Exact European price for nonnegative rates;
    convergence-checked CRR for negative rates. [Tree_not_converged] means the
    negative-rate tree could not establish convergence within 4096 steps.
    [critical_price] is infinity when no exercise boundary is established.
    The CRR branch does not estimate a critical boundary. *)
val price_call : params -> (result, error) Result.t
