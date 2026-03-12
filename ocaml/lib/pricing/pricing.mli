(** Pricing engine interface for Sibyl-DX.

    This module re-exports the pricing submodules for convenient access. *)

(** {1 Mathematical utilities} *)

module Math_utils = Math_utils

(** {1 Black-Scholes pricing} *)

module Black_scholes = Black_scholes

(** {1 Vol surface} *)

module Vol_surface = Vol_surface

(** {1 Exotic option pricing} *)

module Exotic = Exotic
