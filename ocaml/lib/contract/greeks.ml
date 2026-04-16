(** Greeks (option sensitivities) for the Sibyl-DX trading system.

    All Greeks are per-unit (per single contract). Portfolio-level Greeks
    are computed by summing across positions weighted by quantity.

    Convention: theta is expressed as daily P&L (divide annual by 365). *)

open! Core

type t =
  { delta : float
  ; gamma : float
  ; theta : float
  ; vega : float
  ; rho : float
  }
[@@deriving compare, sexp]

let zero = { delta = 0.0; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 }

let scale t factor =
  { delta = t.delta *. factor
  ; gamma = t.gamma *. factor
  ; theta = t.theta *. factor
  ; vega = t.vega *. factor
  ; rho = t.rho *. factor
  }

let add a b =
  { delta = a.delta +. b.delta
  ; gamma = a.gamma +. b.gamma
  ; theta = a.theta +. b.theta
  ; vega = a.vega +. b.vega
  ; rho = a.rho +. b.rho
  }

let sum = List.fold ~init:zero ~f:add

let negate t = scale t (-1.0)

let to_string t =
  sprintf
    "Δ=%.4f  Γ=%.6f  Θ=%.4f  ν=%.4f  ρ=%.4f"
    t.delta
    t.gamma
    t.theta
    t.vega
    t.rho

(** Second-order Greeks — how first-order Greeks change. *)
type second_order =
  { vanna : float   (** dDelta/dVol = dVega/dSpot — cross-gamma between spot and vol *)
  ; volga : float   (** dVega/dVol — convexity of vega; critical for managing vol-of-vol *)
  ; charm : float   (** dDelta/dTime — delta bleed; how delta changes as time passes *)
  ; speed : float   (** dGamma/dSpot — third derivative; curvature of gamma *)
  ; color : float   (** dGamma/dTime — how gamma changes as time passes *)
  }

let second_order_zero =
  { vanna = 0.0; volga = 0.0; charm = 0.0; speed = 0.0; color = 0.0 }
