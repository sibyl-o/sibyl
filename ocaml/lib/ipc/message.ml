(** IPC message types for Sibyl <-> DX file-based communication.

    Protocol: JSON files in /tmp/sibyl-dx/ with atomic writes (tmp + rename).
    - positions.json — OCaml writes after fills, Python reads before signals
    - signals.json   — Python writes ML signals, OCaml reads and may execute
    - halt.json      — either system writes to halt both
    - heartbeat.json — both write their own timestamps *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

(** Position ledger — OCaml writes after every fill, Python reads.

    [asset_class] is optional (added in v2 of the positions schema) and
    omitted entirely when [None] thanks to [@yojson.option]. Python
    writers (the per-broker reconcilers) populate it with broker-native
    strings (e.g. "us_equity", "us_option", "crypto") so OCaml's Greeks
    + deep-hedger consumers can route by exposure type even when the
    instrument string alone doesn't disambiguate. *)
type position_entry =
  { instrument : string
  ; quantity : int
  ; avg_price_cents : int
  ; delta : float
  ; updated_at : string
  ; asset_class : string option [@yojson.option]
  }
[@@deriving yojson]

type position_ledger =
  { positions : position_entry list
  ; total_equity_cents : int
  ; net_delta : float
  ; updated_at : string
  ; source : string  (** "dx" or "sibyl" *)
  ; correlation_id : string option [@yojson.option]
    (** Audit R-P1-2: optional trace ID for cross-language grep. Omitted
        on legacy v2 payloads via [@yojson.option]. *)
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
  ; correlation_id : string option [@yojson.option]
    (** Audit R-P1-2: optional trace ID. *)
  }
[@@deriving yojson]

(** Option execution intent — OCaml is the brain (writes
    order_intent_<intent_id>.json, never calls a broker), Python is the hands
    (validates ADR-002/014 + the risk ladder, executes, writes an [option_ack]).
    Mirrors the Python [OptionIntent] in src/sibyl/ipc/message.py 1:1; a
    cross-language parity test pins the two together. [limit_price_cents] is the
    OCaml mid — intents are limit orders with a short TTL, never market. *)
type option_intent_leg =
  { symbol : string          (** OCC symbol, e.g. "AAPL250620C00150000" *)
  ; underlying : string
  ; option_type : string     (** "call" / "put" *)
  ; strike_cents : int
  ; expiry : string          (** ISO date *)
  ; side : string            (** "BUY" / "SELL" *)
  ; quantity : int           (** contracts *)
  ; limit_price_cents : int
  }
[@@deriving yojson]

type option_intent =
  { schema_version : int
  ; intent_id : string         (** uuid — the order_intent_<intent_id>.json key *)
  ; idempotency_key : string   (** stable across retries → exactly-once *)
  ; leg_group_id : string      (** ties legs into one net-Greeks exposure unit *)
  ; legs : option_intent_leg list
  ; book_sequence : int        (** BookState.sequence the intent was computed on *)
  ; spot_at_calc_cents : int   (** underlying spot at calc → stale-spot abort *)
  ; valid_until_ts : string    (** ISO — reject if now > valid_until (TTL) *)
  ; created_at : string
  ; source : string            (** which OCaml strategy emitted it *)
  ; correlation_id : string option [@yojson.option]
  }
[@@deriving yojson]

(** Python → OCaml acknowledgement of an [option_intent]. [status] ∈
    {accepted, rejected, filled, partial, expired}; [reason] explains a
    rejection/abort ("" on success) — Intent-Ack never silently drops. *)
type option_ack =
  { schema_version : int
  ; intent_id : string         (** echoes the intent *)
  ; status : string
  ; broker_order_ids : string list
  ; filled_quantity : int      (** contracts filled across all legs *)
  ; reason : string
  ; acked_at : string
  ; correlation_id : string option [@yojson.option]
  }
[@@deriving yojson]

(** Halt sentinel — either system can write to halt both. *)
type halt_state =
  { halted : bool
  ; reason : string
  ; source : string  (** "dx" or "sibyl" *)
  ; halted_at : string
  ; correlation_id : string option [@yojson.option]
    (** Audit R-P1-2: optional trace ID for cross-language grep. *)
  }
[@@deriving yojson]

(** Heartbeat — each system writes its own timestamp. *)
type heartbeat =
  { dx_last_seen : string option  [@yojson.option]
  ; sibyl_last_seen : string option  [@yojson.option]
  ; correlation_id : string option  [@yojson.option]
    (** Audit R-P1-2: optional trace ID. *)
  }
[@@deriving yojson]

(** Regime state from Python HMM — written to regime.json *)
type regime_ipc =
  { direction : int               (** 0=bull, 1=neutral, 2=bear *)
  ; direction_probs : float list  (** [P(bull); P(neutral); P(bear)] *)
  ; realized_vol_24h : float
  ; updated_at : string           (** ISO 8601 *)
  ; source : string               (** "hmm_v1", etc. *)
  ; correlation_id : string option [@yojson.option]
    (** Audit R-P1-2: optional trace ID. *)
  }
[@@deriving yojson]

(** Vol regime classification — OCaml writes → vol_regime.json, Python reads. *)
type vol_regime_ipc =
  { vol_regime : string     (** "low" | "medium" | "high" *)
  ; vol_percentile : float  (** 0.0–1.0, percentile rank *)
  ; updated_at : string     (** ISO 8601 UTC *)
  ; correlation_id : string option [@yojson.option]
    (** Audit R-P1-2: optional trace ID. *)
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

(** Per-strike Greeks snapshot from a broker (currently IBKR).

    Added 2026-05-09 (Phase 8 of ADR-004 fan-out): replaces the
    aggregate IV/GEX-only flow with per-strike Greeks needed for
    Israelov strike selection in covered_call/iron_condor strategies.
    NaN for any greek the broker could not compute. *)
type option_chain_greek =
  { expiry : string             (** YYYYMMDD *)
  ; strike : float
  ; right : string              (** "C" or "P" *)
  ; bid : float
  ; ask : float
  ; last : float
  ; iv : float
  ; delta : float
  ; gamma : float
  ; vega : float
  ; theta : float
  }
[@@deriving yojson]

(** Per-ticker options market data — Python writes UW/FMP data, OCaml reads
    for strategy decisions.  Replaces all hardcoded placeholders in
    covered_call/csp/vrp/iron_condor/protective_put strategies. *)
type options_market_data =
  { ticker : string
  ; spot_price_cents : int
  ; iv_30d : float
  ; rv_30d : float
  ; iv_rank : float             (** 0-100, from UW *)
  ; iv_rv_spread : float        (** VRP = IV - RV *)
  ; gex_sign : int              (** +1 = vol suppression, -1 = trending *)
  ; gex_zscore : float
  ; max_pain_cents : int
  ; si_float_pct : float        (** short interest as % of float *)
  ; squeeze_score : float       (** composite squeeze risk *)
  ; pc_ratio : float            (** put/call volume ratio *)
  ; inst_net_buying : float     (** institutional net buying signal *)
  ; insider_conviction : float  (** insider buy/sell ratio *)
  ; analyst_consensus : float   (** -1 to +1 *)
  ; seasonal_return : float     (** expected monthly return *)
  ; dcf_upside : float          (** DCF intrinsic vs market price *)
  ; conviction : float          (** ML model conviction 0-1 *)
  ; shares_held : int           (** current equity position size *)
  ; updated_at : string
  ; chain_greeks : option_chain_greek list [@default []]
    (** Per-strike Greeks from IBKR (Phase 8). Empty when no IBKR
        client wired into Python OptionsDataWriter — strategies fall
        back to the aggregate iv_30d / gex fields when this is []. *)
  }
[@@deriving yojson]

type options_market_data_queue =
  { tickers : options_market_data list
  ; updated_at : string
  }
[@@deriving yojson]

(** Portfolio-level Greeks — OCaml computes, dashboard reads. *)
type portfolio_greeks_ipc =
  { net_delta : float
  ; net_gamma : float
  ; net_vega : float
  ; net_theta : float
  ; n_options_positions : int
  ; n_equity_positions : int
  ; updated_at : string
  }
[@@deriving yojson]

(** Greeks-decomposed P&L attribution — OCaml computes (trading/pnl_attribution.ml),
    Python ML reads as a feature: is the book's P&L theta-carry or directional
    (delta/gamma) or vol (vega)? All values in cents. *)
type pnl_attribution_ipc =
  { date : string
  ; total_pnl_cents : int
  ; delta_pnl_cents : int
  ; gamma_pnl_cents : int
  ; theta_pnl_cents : int
  ; vega_pnl_cents : int
  ; residual_cents : int
  ; cumulative_delta_cents : int
  ; cumulative_gamma_cents : int
  ; cumulative_theta_cents : int
  ; cumulative_vega_cents : int
  ; n_days : int
  ; updated_at : string
  }
[@@deriving yojson]

(** Earnings calendar — Python fetches dates, OCaml reads for entry timing. *)
type earnings_entry =
  { ticker : string
  ; date : string            (** "2026-04-28" *)
  ; time : string            (** "bmo" or "amc" *)
  ; eps_estimate : float option
  ; revenue_estimate : float option
  }
[@@deriving yojson]

type earnings_calendar_ipc =
  { earnings : earnings_entry list
  ; n_upcoming : int
  ; updated_at : string
  }
[@@deriving yojson]

(** Options chain contract — Python fetches from Alpaca, OCaml reads for strategy evaluation. *)
type options_chain_contract =
  { occ_symbol : string        (** "AAPL260508P00255000" *)
  ; underlying : string        (** "AAPL" *)
  ; strike : float             (** strike price in dollars *)
  ; expiry : string            (** "2026-05-08" ISO date *)
  ; contract_type : string     [@key "type"]  (** "call" or "put" *)
  ; bid : float                (** bid price in dollars *)
  ; ask : float                (** ask price in dollars *)
  ; last : float               (** last trade price *)
  ; volume : int               (** daily volume *)
  ; oi : int                   (** open interest *)
  ; iv : float                 (** implied volatility *)
  ; delta : float              (** BS delta *)
  ; gamma : float              (** BS gamma *)
  ; theta : float              (** BS theta (per day) *)
  ; vega : float               (** BS vega *)
  }
[@@deriving yojson]

type options_chain_ticker =
  { underlying : string
  ; contracts : options_chain_contract list
  }
[@@deriving yojson]

type options_chain_queue =
  { tickers : options_chain_ticker list
  ; total_contracts : int
  ; updated_at : string
  }
[@@deriving yojson]

(** Festina conviction — Python writes after each festina execute, OCaml
    reads for strategy gating.  Only HOLD/WATCH verdict tickers are present;
    TRIM/EXIT names are deliberately omitted so CSP/covered-call overlays
    cannot open new positions on names Festina wants to reduce/flatten.
    ADR-002: OCaml DX is a Greeks library for overlays on Festina's
    conviction set — not an autonomous strategy. *)
type festina_conviction =
  { ticker : string
  ; verdict : string           (** "HOLD" | "WATCH" — TRIM/EXIT never written *)
  ; composite : float          (** Conviction composite ∈ [-1, 1] *)
  ; target_weight : float      (** Allocator's target fraction 0..max_position *)
  ; sector : string            (** GICS sector ("Information Technology", etc.) or "_unmapped" *)
  }
[@@deriving yojson]

type festina_conviction_queue =
  { tickers : festina_conviction list
  ; run_id : int
  ; updated_at : string     (** Stamped at WRITE time — ages the write, not the decision. *)
  ; run_at : string [@default ""]
      (** The allocation's own [festina_runs.run_at], ISO 8601 UTC.  Aging
          [updated_at] alone calls every file fresh no matter how old the
          allocation inside it, which is how a 2026-05-05 [run_id=9] queue sat
          behind a 168h staleness guard while the newest run was 102 (#2249).
          [""] means the writer did not know, and every reader must treat that
          as stale — see [Bridge.festina_conviction_staleness_reason]. Defaulted
          than required so a queue written by the previous Python release still
          parses, and lands on the fail-closed branch instead of a parse error
          that reads like "no IPC at all". *)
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
  ; generated_at_epoch : float [@default 0.0]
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

(** Leader trade signal — Python wallet monitor writes, OCaml copy trader reads. *)
type leader_signal =
  { leader_wallet : string        (** 0x-prefixed address *)
  ; leader_name : string          (** username or truncated address *)
  ; leader_rank : int             (** leaderboard rank at time of signal *)
  ; leader_roi : float            (** all-time ROI *)
  ; leader_bucket : string        (** "conviction" | "specialist" | "grinder" | "market_maker" *)
  ; token_id : string             (** Polymarket token/condition ID *)
  ; market_title : string         (** human-readable market name *)
  ; side : string                 (** "BUY" | "SELL" *)
  ; leader_price_cents : int      (** price the leader traded at *)
  ; leader_size : int             (** number of contracts leader bought *)
  ; current_yes_bid : int         (** current orderbook bid *)
  ; current_yes_ask : int         (** current orderbook ask *)
  ; leader_confidence : float     (** derived: leader's implied conviction 0-1 *)
  ; convergence_count : int       (** how many tracked leaders are in this position *)
  ; time_to_resolution_hours : float  (** hours until market resolves, -1 if unknown *)
  ; detected_at : string          (** ISO 8601 UTC *)
  ; domain : string               [@default "general"]  (** classified domain *)
  ; source_exchange : string      [@default "polymarket"]  (** where the leader traded *)
  }
[@@deriving yojson]

(** Leader exit signal — when a tracked leader closes a position. *)
type leader_exit =
  { leader_wallet : string
  ; leader_name : string
  ; token_id : string
  ; market_title : string
  ; exit_side : string            (** "SELL" (sold YES) or "BUY" (sold NO / bought to close) *)
  ; exit_price_cents : int
  ; exit_size : int
  ; convergence_exit_count : int  (** how many leaders exited same market *)
  ; detected_at : string
  ; domain : string               [@default "general"]  (** classified domain *)
  ; source_exchange : string      [@default "polymarket"]  (** where the leader traded *)
  }
[@@deriving yojson]

type leader_signal_queue =
  { signals : leader_signal list
  ; exits : leader_exit list
  ; updated_at : string
  ; scan_cycle : int
  ; leaders_tracked : int
  ; leaders_active : int
  }
[@@deriving yojson]

(** Engine metrics snapshot — raw JSON from Metrics.snapshot, passed through.
    We manually derive yojson since Yojson.Safe.t doesn't have ppx converters. *)
type metrics_ipc =
  { metrics_json : string  (** JSON-encoded metrics snapshot *)
  ; updated_at : string    (** ISO 8601 UTC *)
  }
[@@deriving yojson]
