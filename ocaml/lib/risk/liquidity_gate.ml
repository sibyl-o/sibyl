(** Liquidity gate — Layer 3 of the risk hierarchy.

    Checks orderbook spread and depth before allowing signal execution.
    Wide spreads or thin books get blocked (hard) or scaled (soft).

    Stateless: pure function on config + orderbook. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { max_spread_pct : float          (** Hard block if spread > this fraction of mid. Default 0.15 *)
  ; min_depth_contracts : int       (** Hard block if best level < this many lots. Default 10 *)
  ; scale_threshold_pct : float     (** Soft scale if spread > this but below max. Default 0.08 *)
  ; min_scale : float               (** Floor for soft scaling. Default 0.5 *)
  ; enforce : bool                  (** Master toggle. Default true *)
  }
[@@deriving sexp]

let default_config =
  { max_spread_pct = 0.15
  ; min_depth_contracts = 10
  ; scale_threshold_pct = 0.08
  ; min_scale = 0.5
  ; enforce = true
  }

type check_result =
  { approved : bool
  ; scale : float
  ; spread_pct : float
  ; bid_depth : int
  ; ask_depth : int
  ; reason : string
  }

let pass ?(spread_pct = 0.0) ?(bid_depth = 0) ?(ask_depth = 0) reason =
  { approved = true; scale = 1.0; spread_pct; bid_depth; ask_depth; reason }

(** Check an orderbook against liquidity thresholds. *)
let check (config : config) (ob : orderbook) : check_result =
  if not config.enforce then pass "enforce_off"
  else
    match ob.bids, ob.asks with
    | [], _ | _, [] ->
      (* Empty book — BLOCK, not pass. An empty orderbook is not liquid;
         during flash crashes bids evaporate and we would otherwise keep
         submitting orders into a void. If pre-market pass-through is
         desired, it must be an explicit config flag, not the default. *)
      { approved = false; scale = 0.0; spread_pct = 0.0
      ; bid_depth = 0; ask_depth = 0
      ; reason = "empty_book" }
    | bid :: _, ask :: _ ->
      let mid = (bid.price_cents + ask.price_cents) / 2 in
      if mid <= 0 then
        { approved = false; scale = 0.0; spread_pct = 0.0
        ; bid_depth = bid.quantity; ask_depth = ask.quantity
        ; reason = "zero_mid_price" }
      else
        let spread_pct =
          Float.of_int (ask.price_cents - bid.price_cents) /. Float.of_int mid
        in
        let bid_depth = bid.quantity in
        let ask_depth = ask.quantity in
        let best_depth = Int.min bid_depth ask_depth in
        (* Hard block: spread too wide or depth too thin *)
        if Float.(spread_pct > config.max_spread_pct) then
          { approved = false; scale = 0.0; spread_pct; bid_depth; ask_depth
          ; reason = "spread_too_wide" }
        else if best_depth < config.min_depth_contracts then
          { approved = false; scale = 0.0; spread_pct; bid_depth; ask_depth
          ; reason = "thin_book" }
        (* Soft scale: spread in warning zone *)
        else if Float.(spread_pct > config.scale_threshold_pct) then
          let range = config.max_spread_pct -. config.scale_threshold_pct in
          let frac =
            if Float.(range <= 0.0) then 1.0
            else (spread_pct -. config.scale_threshold_pct) /. range
          in
          let scale = Float.max config.min_scale (1.0 -. frac *. (1.0 -. config.min_scale)) in
          { approved = true; scale; spread_pct; bid_depth; ask_depth
          ; reason = "moderate_spread" }
        (* All clear *)
        else
          { approved = true; scale = 1.0; spread_pct; bid_depth; ask_depth
          ; reason = "liquid" }
