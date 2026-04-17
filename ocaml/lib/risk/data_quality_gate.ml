(** Data quality gate — validates OCaml-side inputs before execution.

    Catches stale IPC signals, corrupt orderbooks, price jumps, and
    invalid confidence values. Complements Python's FeatureHealth
    (which validates ML features before they reach IPC).

    Lightly stateful: tracks last known mid prices per instrument. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { max_signal_age_s : float        (** Hard block if signal older than this. Default 300.0 *)
  ; max_orderbook_age_s : float     (** Hard block if OB older than this. Default 60.0 *)
  ; max_price_change_pct : float    (** Soft scale if mid jumps more than this. Default 0.50 *)
  ; enforce : bool                  (** Master toggle. Default true *)
  }
[@@deriving sexp]

let default_config =
  { max_signal_age_s = 300.0
  ; max_orderbook_age_s = 60.0
  ; max_price_change_pct = 0.50
  ; enforce = true
  }

type check_result =
  { approved : bool
  ; scale : float
  ; reason : string
  }

type t =
  { config : config
  ; last_prices : (string, int) Hashtbl.t   (** instrument key -> last mid_cents *)
  }

let create config =
  { config; last_prices = Hashtbl.create (module String) }

let pass reason = { approved = true; scale = 1.0; reason }

(** Check data quality for a single orderbook + signal metadata. *)
let check t ~(orderbook : orderbook) ~(signal_age_s : float) ~(confidence : float)
  : check_result
  =
  if not t.config.enforce then pass "enforce_off"
  else
    (* 1. Signal staleness *)
    if Float.(signal_age_s > t.config.max_signal_age_s) then
      { approved = false; scale = 0.0
      ; reason = sprintf "stale_signal: %.0fs > %.0fs" signal_age_s t.config.max_signal_age_s }
    (* 2. Confidence bounds *)
    else if Float.(confidence < 0.0) || Float.(confidence > 1.0) then
      { approved = false; scale = 0.0
      ; reason = sprintf "invalid_confidence: %.4f" confidence }
    (* 3. Orderbook freshness *)
    else
      let ob_age_s =
        Time_ns.Span.to_sec (Time_ns.diff (Time_ns.now ()) orderbook.timestamp)
      in
      if Float.(ob_age_s > t.config.max_orderbook_age_s) then
        { approved = false; scale = 0.0
        ; reason = sprintf "stale_orderbook: %.0fs > %.0fs" ob_age_s t.config.max_orderbook_age_s }
      (* 4. Empty orderbook *)
      else
        let mid_cents = mid_price_cents orderbook in
        match mid_cents with
        | None ->
          (* Empty book — BLOCK. Scaling down (0.5) was fail-open for
             a condition that means "no prices to trade against". *)
          { approved = false; scale = 0.0; reason = "empty_orderbook" }
        | Some mid when mid <= 0 ->
          { approved = false; scale = 0.0; reason = "zero_mid_price" }
        | Some mid ->
          (* 5. Price jump detection *)
          let key = instrument_to_string orderbook.instrument in
          let result =
            match Hashtbl.find t.last_prices key with
            | None ->
              pass "first_observation"
            | Some prev when prev <= 0 ->
              pass "prev_zero"
            | Some prev ->
              let change_pct =
                Float.abs (Float.of_int (mid - prev) /. Float.of_int prev)
              in
              if Float.(change_pct > t.config.max_price_change_pct) then
                { approved = true; scale = 0.5
                ; reason = sprintf "price_jump: %.1f%%" (change_pct *. 100.0) }
              else
                pass "clean"
          in
          Hashtbl.set t.last_prices ~key ~data:mid;
          result

(** Update last known price without running checks. *)
let update_price t ~instrument ~mid_cents =
  if mid_cents > 0 then
    Hashtbl.set t.last_prices ~key:instrument ~data:mid_cents
