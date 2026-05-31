(** Barone-Adesi & Whaley (1987) American-call approximation (β=1, non-dividend).
    OCaml port of [src/sibyl/domains/crypto/american_pricer.py:BAWPricer]. *)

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
[@@deriving sexp]

(** Price an American call via the BAW approximation. [Error] only for
    non-positive spot/strike; degenerate tte/vol fall back to intrinsic value
    (matching the Python reference). *)
val price_call : params -> (result, error) Result.t
