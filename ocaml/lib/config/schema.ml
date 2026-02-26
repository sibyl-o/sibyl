(** Configuration types for Sibyl-DX.

    Mirrors Sibyl's TOML config pattern. *)

open! Core
open Sibyl_contract.Instrument

type exchange_config =
  { exchange : exchange
  ; paper_mode : bool
  ; api_key : string option
  ; api_secret : string option
  ; testnet : bool
  ; ws_reconnect_max_s : float
  }
[@@deriving sexp]

type risk_config =
  { max_abs_delta : float
  ; max_abs_gamma : float
  ; max_abs_vega : float
  ; max_concentration : float
  ; initial_balance_cents : int
  }
[@@deriving sexp]

type strategy_config =
  { name : string
  ; params : (string * string) list
  }
[@@deriving sexp]

type t =
  { exchange : exchange_config
  ; risk : risk_config
  ; strategy : strategy_config
  ; log_level : string
  }
[@@deriving sexp]

let default =
  { exchange =
      { exchange = Deribit
      ; paper_mode = true
      ; api_key = None
      ; api_secret = None
      ; testnet = true
      ; ws_reconnect_max_s = 60.0
      }
  ; risk =
      { max_abs_delta = 100.0
      ; max_abs_gamma = 50.0
      ; max_abs_vega = 10000.0
      ; max_concentration = 0.30
      ; initial_balance_cents = 10_000_00
      }
  ; strategy =
      { name = "delta_hedge"
      ; params = []
      }
  ; log_level = "info"
  }
