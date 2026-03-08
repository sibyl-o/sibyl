(** IPC message types for Sibyl <-> DX file-based communication.

    Protocol: JSON files in /tmp/sibyl-dx/ with atomic writes (tmp + rename).
    - positions.json — OCaml writes after fills, Python reads before signals
    - signals.json   — Python writes ML signals, OCaml reads and may execute
    - halt.json      — either system writes to halt both
    - heartbeat.json — both write their own timestamps *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

(** Position ledger — OCaml writes after every fill, Python reads. *)
type position_entry =
  { instrument : string
  ; quantity : int
  ; avg_price_cents : int
  ; delta : float
  ; updated_at : string
  }
[@@deriving yojson]

type position_ledger =
  { positions : position_entry list
  ; total_equity_cents : int
  ; net_delta : float
  ; updated_at : string
  ; source : string  (** "dx" or "sibyl" *)
  }
[@@deriving yojson]

(** Signal queue — Python writes ML signals, OCaml reads. *)
type ml_signal =
  { instrument : string
  ; side : string       (** "BUY" / "SELL" *)
  ; confidence : float
  ; regime : int        (** 0=bull, 1=neutral, 2=bear *)
  ; source : string     (** "crypto_v6", "nfl_v3", etc. *)
  ; created_at : string
  }
[@@deriving yojson]

type signal_queue =
  { signals : ml_signal list
  ; updated_at : string
  }
[@@deriving yojson]

(** Halt sentinel — either system can write to halt both. *)
type halt_state =
  { halted : bool
  ; reason : string
  ; source : string  (** "dx" or "sibyl" *)
  ; halted_at : string
  }
[@@deriving yojson]

(** Heartbeat — each system writes its own timestamp. *)
type heartbeat =
  { dx_last_seen : string option  [@yojson.option]
  ; sibyl_last_seen : string option  [@yojson.option]
  }
[@@deriving yojson]

(** Regime state from Python HMM — written to regime.json *)
type regime_ipc =
  { direction : int               (** 0=bull, 1=neutral, 2=bear *)
  ; direction_probs : float list  (** [P(bull); P(neutral); P(bear)] *)
  ; realized_vol_24h : float
  ; updated_at : string           (** ISO 8601 *)
  ; source : string               (** "hmm_v1", etc. *)
  }
[@@deriving yojson]

(** Vol regime classification — OCaml writes → vol_regime.json, Python reads. *)
type vol_regime_ipc =
  { vol_regime : string     (** "low" | "medium" | "high" *)
  ; vol_percentile : float  (** 0.0–1.0, percentile rank *)
  ; updated_at : string     (** ISO 8601 UTC *)
  }
[@@deriving yojson]

(** Vol arb SVI z-score summary — OCaml writes → vol_arb_status.json, Python reads. *)
type vol_arb_ipc =
  { mean_zscore : float  (** mean |z-score| across scored options *)
  ; net_skew : float     (** signed mean z — negative = IV cheap, positive = IV rich *)
  ; n_expiries : int     (** number of distinct expiries with surface fit *)
  ; updated_at : string  (** ISO 8601 UTC *)
  }
[@@deriving yojson]

(** Contract edge — Python writes per-contract edges, OCaml reads for execution. *)
type contract_edge =
  { contract_id : string       (** "KXBTC-260315-T95000" *)
  ; domain : string            (** "crypto", "economics" *)
  ; exchange : string          (** "kalshi" or "polymarket" *)
  ; model_prob_cents : int     (** 1-99 *)
  ; market_mid_cents : int
  ; yes_bid_cents : int
  ; yes_ask_cents : int
  ; gross_edge_cents : int     (** signed: positive = buy YES *)
  ; rt_cost_cents : int
  ; net_edge_cents : int       (** |gross| - rt_cost *)
  ; kelly_fraction : float     (** pre-capped *)
  ; confidence : float
  ; model_source : string      (** "crypto_v11" *)
  ; volume_24h : int
  ; open_interest : int
  }
[@@deriving yojson]

type edge_queue =
  { edges : contract_edge list
  ; updated_at : string
  ; scan_cycle : int
  }
[@@deriving yojson]

(** Arb opportunity — Python detects cross-exchange arbs, OCaml executes. *)
type arb_opportunity =
  { pair_id : string
  ; kalshi_ticker : string
  ; polymarket_token_id : string
  ; kalshi_yes_bid : int
  ; kalshi_yes_ask : int
  ; poly_yes_bid : int
  ; poly_yes_ask : int
  ; direction : string         (** "buy_kalshi_sell_poly" or inverse *)
  ; gross_arb_cents : int
  ; net_arb_cents : int        (** after both exchanges' costs *)
  ; max_quantity : int
  }
[@@deriving yojson]

type arb_queue =
  { opportunities : arb_opportunity list
  ; updated_at : string
  ; scan_cycle : int
  }
[@@deriving yojson]

(** Hedge weights notification — Python writes after training, OCaml reads on demand. *)
type hedge_weights_ipc =
  { weights_path : string       (** Path to NN weights JSON *)
  ; normalizer_path : string    (** Path to feature normalizer JSON *)
  ; version : string            (** Model version string *)
  ; updated_at : string         (** ISO 8601 UTC *)
  }
[@@deriving yojson]

(** Engine metrics snapshot — raw JSON from Metrics.snapshot, passed through.
    We manually derive yojson since Yojson.Safe.t doesn't have ppx converters. *)
type metrics_ipc =
  { metrics_json : string  (** JSON-encoded metrics snapshot *)
  ; updated_at : string    (** ISO 8601 UTC *)
  }
[@@deriving yojson]
