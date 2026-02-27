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
  ; max_daily_loss_pct : float
  ; max_drawdown_pct : float
  ; max_consecutive_errors : int
  ; max_position_pct : float
  ; max_exposure_pct : float
  ; max_underlying_pct : float
  ; min_margin_reserve_pct : float
  }
[@@deriving sexp]

type delta_hedge_config =
  { hedge_tolerance : float        (** |net_delta| threshold to trigger hedge *)
  ; hedge_instrument : string      (** Instrument to hedge with (e.g. "BTC-PERPETUAL") *)
  ; rebalance_interval_s : float   (** Seconds between hedge checks *)
  ; max_hedge_lots : int           (** Max contracts per hedge order *)
  }
[@@deriving sexp]

type vol_arb_config =
  { entry_z : float              (** z-score threshold to open, default 2.0 *)
  ; exit_z : float               (** z-score threshold to close, default 0.5 *)
  ; max_lots : int               (** max signals per tick, default 5 *)
  ; refit_ticks : int            (** refit SVI every N ticks, default 10 *)
  ; hedge_instrument : string    (** perp for delta hedge, default "BTC-PERPETUAL" *)
  }
[@@deriving sexp]

type vpin_config =
  { bucket_volume : int
  ; n_buckets : int
  ; toxicity_threshold : float
  ; scale_threshold : float
  ; min_scale : float
  }
[@@deriving sexp]

type execution_config =
  { slice_threshold : int          (** Orders above this get sliced, default 10 *)
  ; risk_aversion : float
  ; temporary_impact : float
  ; permanent_impact : float
  ; volatility : float
  ; n_steps : int
  }
[@@deriving sexp]

type strategy_config =
  { name : string
  ; params : (string * string) list
  ; delta_hedge : delta_hedge_config option
  ; vol_arb : vol_arb_config option
  }
[@@deriving sexp]

type t =
  { exchange : exchange_config
  ; risk : risk_config
  ; strategy : strategy_config
  ; instruments : string list      (** Instruments to subscribe to *)
  ; checkpoint_path : string       (** Path for position checkpoint JSON *)
  ; log_level : string
  ; log_path : string option       (** JSONL log file path *)
  ; rate : float                   (** Risk-free rate for BS pricing *)
  ; vpin : vpin_config option      (** VPIN toxicity gate config *)
  ; execution : execution_config option  (** Almgren-Chriss execution config *)
  }
[@@deriving sexp]

let default_delta_hedge =
  { hedge_tolerance = 0.5
  ; hedge_instrument = "BTC-PERPETUAL"
  ; rebalance_interval_s = 10.0
  ; max_hedge_lots = 10
  }

let default_vol_arb =
  { entry_z = 2.0
  ; exit_z = 0.5
  ; max_lots = 5
  ; refit_ticks = 10
  ; hedge_instrument = "BTC-PERPETUAL"
  }

let default_vpin =
  { bucket_volume = 100
  ; n_buckets = 50
  ; toxicity_threshold = 0.7
  ; scale_threshold = 0.5
  ; min_scale = 0.3
  }

let default_execution =
  { slice_threshold = 10
  ; risk_aversion = 1e-6
  ; temporary_impact = 0.1
  ; permanent_impact = 0.01
  ; volatility = 0.02
  ; n_steps = 10
  }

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
      ; max_daily_loss_pct = 0.10
      ; max_drawdown_pct = 0.20
      ; max_consecutive_errors = 10
      ; max_position_pct = 0.15
      ; max_exposure_pct = 0.50
      ; max_underlying_pct = 0.30
      ; min_margin_reserve_pct = 0.30
      }
  ; strategy =
      { name = "delta_hedge"
      ; params = []
      ; delta_hedge = Some default_delta_hedge
      ; vol_arb = None
      }
  ; instruments = [ "BTC-PERPETUAL" ]
  ; checkpoint_path = "data/dx_paper_checkpoint.json"
  ; log_level = "info"
  ; log_path = None
  ; rate = 0.05
  ; vpin = None
  ; execution = None
  }
