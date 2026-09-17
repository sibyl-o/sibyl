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
  ; day_basis : string
        (** Which civil day this book's daily-loss budget runs on, by name:
            KALSHI_ET, NYSE_SESSION, CME_TRADE_DATE, VENUE_UTC or INTERNAL_UTC.

            EMPTY means the book declared nothing. That is deliberately distinct
            from an explicit ["INTERNAL_UTC"]: the engine falls back to UTC either
            way, but it can only say so out loud if it can tell the two apart, and
            a book silently seated on UTC is the defect this field exists to stop.

            Carried as a string because [Sibyl_config] does not depend on
            [Sibyl_risk], where [Civil.t] lives. The name is resolved -- and a typo
            rejected -- at the point the kill switch is built. *)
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
  ; surface_model : string       (** "svi" or "sabr", default "svi" *)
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
  ; algorithm : string             (** "almgren_chriss" | "twap" | "vwap" *)
  }
[@@deriving sexp]

type kyle_lambda_config =
  { window : int
  ; min_observations : int
  ; regularization : float
  }
[@@deriving sexp]

type propagator_config =
  { eta : float
  ; delta : float
  ; gamma : float
  ; min_calibration_fills : int
  ; recalibrate_interval : int
  }
[@@deriving sexp]

type feed_metrics_config =
  { window : int
  ; report_interval : int
  }
[@@deriving sexp]

type deep_hedger_config =
  { hedge_instrument : string       (** Instrument to hedge with (e.g. "BTC-PERPETUAL") *)
  ; max_hedge_lots : int            (** Max contracts per hedge order *)
  ; weights_path : string           (** Path to NN weights JSON *)
  ; normalizer_path : string        (** Path to feature normalizer JSON *)
  ; window_size : int               (** Number of ticks in sliding window *)
  ; cost_bps : float                (** Transaction cost in basis points (for feature) *)
  ; fallback_tolerance : float      (** Delta tolerance when in fallback mode *)
  ; rebalance_interval_s : float    (** Min seconds between hedge signals *)
  }
[@@deriving sexp]

type market_maker_config =
  { gamma : float
  ; sigma : float
  ; k : float
  ; horizon_s : float
  ; max_position : int
  ; min_spread_cents : int
  ; skew_factor : float
  ; mm_instrument : string
  ; refresh_threshold_pct : float
  ; adverse_threshold_bps : float
  ; adverse_eval_delay_s : float
  ; adverse_spread_mult : float
  }
[@@deriving sexp]

type pin_model_config =
  { window : int
  ; bucket_size : int
  ; pin_threshold : float
  ; min_observations : int
  }
[@@deriving sexp]

type liquidity_config =
  { max_spread_pct : float
  ; min_depth_contracts : int
  ; scale_threshold_pct : float
  ; min_scale : float
  ; enforce : bool
  }
[@@deriving sexp]

type data_quality_config =
  { max_signal_age_s : float
  ; max_orderbook_age_s : float
  ; max_price_change_pct : float
  ; enforce : bool
  }
[@@deriving sexp]

type cvar_config =
  { confidence : float
  ; threshold_quantile : float
  ; min_observations : int
  ; elevated_cvar_cents : int
  ; extreme_cvar_cents : int
  ; window_days : int
  ; refit_interval : int
  ; equity_cents : int
  }
[@@deriving sexp]

type flash_crash_config =
  { cusum_threshold : float
  ; cusum_drift : float
  ; vpin_threshold : float
  ; spread_multiplier : float
  ; cooldown_s : float
  ; spread_baseline_window : int
  ; enabled : bool
  }
[@@deriving sexp]

type regime_config =
  { max_stale_s : float           (** Max age of IPC regime before fallback, default 30.0 *)
  ; vol_short_window : int        (** Short vol window for realized vol, default 30 *)
  ; vol_long_window : int         (** Long vol history window for percentile, default 720 *)
  ; enabled : bool                (** Master enable/disable, default false *)
  }
[@@deriving sexp]

type signal_consumer_config =
  { max_age_s : float             (** Shared ML-signal TTL incl. covered call, default300s *)
  ; default_quantity : int        (** Default quantity for low-confidence signals *)
  ; max_quantity : int            (** Max quantity scaled from confidence *)
  ; enabled : bool                (** Enable IPC signal consumption, default false *)
  }
[@@deriving sexp]

type reconciliation_config =
  { interval : int                (** Run reconciliation every N cycles, default 10 *)
  ; flatten_mismatches : bool     (** Generate corrective signals on mismatch, default false *)
  }
[@@deriving sexp]

type margin_gate_config =
  { warn_threshold : float        (** Start scaling, default 0.60 *)
  ; block_threshold : float       (** Block all new trades, default 0.80 *)
  ; min_scale : float             (** Floor for scaling, default 0.30 *)
  ; enabled : bool
  }
[@@deriving sexp]

type edge_harvester_config =
  { min_net_edge_cents : int
  ; max_simultaneous_positions : int
  ; max_position_per_contract : int
  ; kelly_fraction_cap : float
  ; bankroll_cents : int
  ; exit_edge_cents : int
  ; scan_stale_seconds : float
  }
[@@deriving sexp]

(** Cash-secured-put gate OVERRIDES, from the TOML's [[csp]] section.

    Every field is an option, and [None] means "not set in the TOML, keep the
    compiled default".  That is deliberate: it leaves
    [Csp_strategy.default_config] the single source of the default values, so
    this record cannot silently drift away from them (the usual failure of a
    parallel defaults table).  main.ml folds the [Some]s onto that record.

    Why it exists: until #2249 the CSP gates were frozen in
    [Csp_strategy.default_config] and [bin/main.ml] passed that record
    verbatim, so [configs/paper_alpaca_delta_hedge.toml]'s [[strategy]] block
    — which documents the gates in prose, including "composite >=
    conviction_min=0.60" — configured NOTHING.  The file even told the operator
    to "set require_festina=false in csp_strategy.default_config", i.e. to edit
    OCaml source and rebuild, because there was no other way to reach it.

    DELIBERATELY ABSENT: [target_dte_days], [max_dte_days], [min_dte_days],
    [profit_target_pct] and [max_portfolio_pct].  Those fields exist on
    [Csp_strategy.config] but [Csp_strategy.create_strategy] never reads them —
    there is no DTE filter in the candidate fold at all.  Exposing them here
    would ship five knobs that do nothing, which is the exact bug this record
    exists to fix for [conviction_min].  They are tracked separately; when the
    DTE window is actually enforced, add them here in the same commit. *)
type csp_config =
  { iv_rank_min : float option
  ; conviction_min : float option
  ; delta_target : float option
  ; max_positions : int option
  ; min_premium_cents : int option
  ; max_csp_per_sector : int option
  ; festina_max_age_hours : float option
  ; require_festina : bool option
  ; earnings_premium_mult : float option
  }
[@@deriving sexp]

type strategy_config =
  { name : string
  ; params : (string * string) list
  ; delta_hedge : delta_hedge_config option
  ; vol_arb : vol_arb_config option
  ; market_maker : market_maker_config option
  ; deep_hedger : deep_hedger_config option
  ; edge_harvester : edge_harvester_config option
  ; csp : csp_config option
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
  ; kyle_lambda : kyle_lambda_config option
  ; propagator : propagator_config option
  ; feed_metrics : feed_metrics_config option
  ; pin_model : pin_model_config option
  ; stale_order_threshold_s : float  (** Order staleness threshold (default 30.0) *)
  ; margin_cache_ttl_s : float       (** Margin cache TTL seconds (default 5.0) *)
  ; flatten_on_shutdown : bool       (** Flatten all positions on shutdown (default true) *)
  ; backtest_data_path : string option     (** None = synthetic data *)
  ; backtest_snapshots : int option        (** Number of synthetic snapshots, default 1000 *)
  ; backtest_start_price : int option      (** Start price in cents, default 5000000 = $50,000 *)
  ; backtest_output_path : string option   (** Path to write JSON results, None = stdout only *)
  ; liquidity : liquidity_config option
  ; data_quality : data_quality_config option
  ; cvar : cvar_config option
  ; flash_crash : flash_crash_config option
  ; regime : regime_config option
  ; signal_consumer : signal_consumer_config option
  ; reconciliation : reconciliation_config option
  ; margin_gate : margin_gate_config option
  ; cycle_timeout_s : float            (** Max seconds per trading cycle, default 30.0 *)
  ; ipc_heartbeat_timeout_s : float    (** Max seconds before IPC heartbeat is stale, default 60.0 *)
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
  ; surface_model = "svi"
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
  ; algorithm = "almgren_chriss"
  }

let default_kyle_lambda =
  { window = 100; min_observations = 20; regularization = 1e-8 }

let default_propagator =
  { eta = 1.0; delta = 0.5; gamma = 0.5
  ; min_calibration_fills = 20; recalibrate_interval = 100 }

let default_feed_metrics =
  { window = 100; report_interval = 50 }

let default_deep_hedger =
  { hedge_instrument = "BTC-PERPETUAL"
  ; max_hedge_lots = 10
  ; weights_path = "models/deep_hedge/hedge_weights.json"
  ; normalizer_path = "models/deep_hedge/hedge_normalizer.json"
  ; window_size = 10
  ; cost_bps = 5.0
  ; fallback_tolerance = 0.5
  ; rebalance_interval_s = 10.0
  }

let default_market_maker =
  { gamma = 0.001; sigma = 0.50; k = 0.10; horizon_s = 3600.0
  ; max_position = 10; min_spread_cents = 1; skew_factor = 0.50
  ; mm_instrument = "BTC-PERPETUAL"
  ; refresh_threshold_pct = 0.005
  ; adverse_threshold_bps = 30.0; adverse_eval_delay_s = 5.0
  ; adverse_spread_mult = 1.5
  }

let default_pin_model =
  { window = 50; bucket_size = 20; pin_threshold = 0.30
  ; min_observations = 100
  }

let default_liquidity =
  { max_spread_pct = 0.15; min_depth_contracts = 10
  ; scale_threshold_pct = 0.08; min_scale = 0.5; enforce = true }

let default_data_quality =
  { max_signal_age_s = 300.0; max_orderbook_age_s = 60.0
  ; max_price_change_pct = 0.50; enforce = true }

let default_cvar =
  { confidence = 0.95; threshold_quantile = 0.90; min_observations = 30
  ; elevated_cvar_cents = 5000; extreme_cvar_cents = 10000
  ; window_days = 60; refit_interval = 50; equity_cents = 100_000 }

let default_flash_crash =
  { cusum_threshold = 8.0; cusum_drift = 0.5; vpin_threshold = 0.8
  ; spread_multiplier = 3.0; cooldown_s = 600.0; spread_baseline_window = 50
  ; enabled = false }

let default_regime =
  { max_stale_s = 30.0; vol_short_window = 30; vol_long_window = 720; enabled = false }

let default_signal_consumer =
  { max_age_s = 300.; default_quantity = 1; max_quantity = 10; enabled = false }

let default_reconciliation =
  { interval = 10; flatten_mismatches = false }

let default_edge_harvester =
  { min_net_edge_cents = 2
  ; max_simultaneous_positions = 20
  ; max_position_per_contract = 10
  ; kelly_fraction_cap = 0.10
  ; bankroll_cents = 10_000
  ; exit_edge_cents = 0
  ; scan_stale_seconds = 120.0
  }

let default_margin_gate =
  { warn_threshold = 0.60
  ; block_threshold = 0.80
  ; min_scale = 0.30
  ; enabled = true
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
      ; day_basis = "" (* undeclared; see the field comment *)
      }
  ; strategy =
      { name = "delta_hedge"
      ; params = []
      ; delta_hedge = Some default_delta_hedge
      ; vol_arb = None
      ; market_maker = None
      ; deep_hedger = None
      ; edge_harvester = None
      ; csp = None
      }
  ; instruments = [ "BTC-PERPETUAL" ]
  ; checkpoint_path = "data/dx_paper_checkpoint.json"
  ; log_level = "info"
  ; log_path = None
  ; rate = 0.05
  ; vpin = None
  ; execution = None
  ; kyle_lambda = None
  ; propagator = None
  ; feed_metrics = None
  ; pin_model = None
  ; stale_order_threshold_s = 30.0
  ; margin_cache_ttl_s = 5.0
  ; flatten_on_shutdown = true
  ; backtest_data_path = None
  ; backtest_snapshots = None
  ; backtest_start_price = None
  ; backtest_output_path = None
  ; liquidity = None
  ; data_quality = None
  ; cvar = None
  ; flash_crash = None
  ; regime = None
  ; signal_consumer = None
  ; reconciliation = None
  ; margin_gate = None
  ; cycle_timeout_s = 30.0
  ; ipc_heartbeat_timeout_s = 60.0
  }
