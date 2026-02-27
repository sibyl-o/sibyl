(** Two-axis regime state: market direction × volatility level.

    Direction comes from Python HMM via IPC (or native fallback).
    Volatility is computed natively from rolling realized vol percentile. *)

open! Core

type direction = Bull | Neutral | Bear
[@@deriving sexp, compare]

type vol_level = Low_vol | Normal_vol | High_vol
[@@deriving sexp, compare]

type regime_state =
  { direction : direction
  ; direction_probs : float * float * float   (** P(bull), P(neutral), P(bear) *)
  ; vol_level : vol_level
  ; realized_vol : float                       (** annualized *)
  ; updated_at : float                         (** Unix timestamp *)
  ; source : string                            (** "ipc" | "native" | "default" *)
  }

let int_of_direction = function Bull -> 0 | Neutral -> 1 | Bear -> 2

let direction_of_int = function 0 -> Bull | 1 -> Neutral | 2 -> Bear | _ -> Neutral

let int_of_vol_level = function Low_vol -> 0 | Normal_vol -> 1 | High_vol -> 2

let vol_level_of_int = function 0 -> Low_vol | 1 -> Normal_vol | 2 -> High_vol | _ -> Normal_vol

let default_regime_state =
  { direction = Neutral
  ; direction_probs = (0.333, 0.334, 0.333)
  ; vol_level = Normal_vol
  ; realized_vol = 0.0
  ; updated_at = 0.0
  ; source = "default"
  }
