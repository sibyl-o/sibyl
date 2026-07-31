(** Phase-4 seed measurement tap: strategy-tagged placements → options trade log.

    The dx paper engines place orders DIRECTLY via the exchange client
    (Trader.execute_checked → E.place_order), so their fills never reached the
    strategy-tagged log that the per-strategy sleeve ledger
    (src/sibyl/trading/sleeves/options_sleeve.py) replays — Phase-0 attribution
    only saw OptionsOrderProxy-routed flow. This module closes that gap with one
    JSONL line per placement response, byte-compatible with
    src/sibyl/execution/options_trade_log.py::append_trade_log_entry.

    ENV-GATED: [append] is a no-op unless SIBYL_DX_TRADE_LOG is set (the
    sibyl-strat@ seed units set it to "data/options_trades.jsonl"; the legacy
    sibyl-dx-paper unit does not, so the deployed CSP wheel is unchanged).

    FAIL-SOFT: an append failure warns on stderr and never raises into the
    trading cycle (measurement must not break the order loop).

    BOOKING CONVENTION (pre-registered in the manifest cost_model): any
    placement not Cancelled/Rejected logs status="filled" ("partial" for
    Partially_filled). filled_quantity=0 triggers the Python ledger's legacy
    fallback: FULL leg qty booked at the entry fill price = the order's limit
    ("Alpaca paper fills limits at-or-better"). A later-cancelled resting order
    may book a phantom entry — documented bias, superseded by the Phase-5 fill
    simulator. Mirror-direction bias: a Partially_filled placement response
    books only the reported partial qty, and the later remainder fill is never
    re-observed (no OCaml FillTracker polls the order to completion) — an
    under-book, the opposite skew from the phantom-entry case above; same
    Phase-5 fill-sim supersession.

    Phase-5 W1-C: lines carry nullable bid_cents/ask_cents/quote_ts from the
    caller's preflight orderbook (Null when no book is in scope). *)
open! Core

let env_path : string option Lazy.t = lazy (Sys.getenv "SIBYL_DX_TRADE_LOG")

(* Which build wrote this line (2026-07-31). Read from the environment, which
   systemd pins at exec time — so an engine that was NOT restarted keeps
   reporting its old SHA even after the checkout advances underneath it. That
   staleness-preserving property is the entire point.

   Deliberately env rather than a dune build-time embed: a rule regenerating a
   module from [git rev-parse] would invalidate the whole 249-file OCaml build
   on every commit, adding minutes to every deploy. Known imprecision, stated
   rather than hidden — dune is incremental, so on a deploy that touched no
   OCaml the injected SHA over-claims THIS binary's provenance.

   Why the OCaml half is not optional: sibyl-strat@.service writes the Aug-19
   Family-A fills and is Restart=always + WatchdogSec=300, the most silently
   self-upgrading unit in the fleet. A Python-only stamp would leave exactly
   the pre-registered data unstamped. *)
let build_sha : string option Lazy.t = lazy (Sys.getenv "SIBYL_BUILD_SHA")

let build_sha_json () : Yojson.Safe.t =
  match Lazy.force build_sha with
  | Some s when not (String.is_empty (String.strip s)) -> `String (String.strip s)
  | _ -> `Null
;;

let symbol_of_instrument (inst : Sibyl_contract.Instrument.instrument) : string =
  match inst with
  | Option o -> Sibyl_exchange.Alpaca.occ_symbol_of_option o
  | Future f -> f.underlying
  | Binary _ -> Sibyl_contract.Instrument.instrument_to_string inst

let underlying_of_instrument (inst : Sibyl_contract.Instrument.instrument) : string =
  match inst with
  | Option o -> o.underlying
  | Future f -> f.underlying
  | Binary _ -> Sibyl_contract.Instrument.instrument_to_string inst

let status_string (s : Sibyl_contract.Instrument.order_status) : string option =
  match s with
  | Cancelled | Rejected -> None
  | Partially_filled -> Some "partial"
  | Filled | Pending | Open -> Some "filled"

(* Phase-5 W1-C: nullable NBBO capture. The preflight orderbook for the traded
   instrument is passed by the caller when in scope; an absent/empty book emits
   Null — honest absence, never a fabricated quote. *)
let quote_fields (book : Sibyl_contract.Instrument.orderbook option) :
    Yojson.Safe.t * Yojson.Safe.t * Yojson.Safe.t =
  match book with
  | None -> (`Null, `Null, `Null)
  | Some b ->
    let best (levels : Sibyl_contract.Instrument.level list) : Yojson.Safe.t =
      match levels with [] -> `Null | l :: _ -> `Int l.price_cents
    in
    let ts =
      (* Mirror Bridge.now_iso's format for a GIVEN Time_ns. *)
      Time_float.to_string_iso8601_basic
        (Time_ns.to_time_float_round_nearest b.timestamp)
        ~zone:Time_float.Zone.utc
    in
    (best b.bids, best b.asks, `String ts)

(* Trailing () erases ?book at call sites that omit it (an optional followed
   only by labeled args is otherwise uncommittable — warning 16). *)
let append_to ?book ~(path : string) ~(strategy : string)
    ~(order : Sibyl_contract.Instrument.order) () : unit =
  try
    match status_string order.status with
    | None -> ()
    | Some status ->
      let side = match order.side with Buy -> "buy" | Sell -> "sell" in
      let symbol = symbol_of_instrument order.instrument in
      let bid_json, ask_json, quote_ts_json = quote_fields book in
      let json : Yojson.Safe.t =
        `Assoc
          [ "timestamp", `String (Sibyl_ipc.Bridge.now_iso ())
          ; "request_id", `String order.id
          ; "strategy", `String strategy
          ; "underlying", `String (underlying_of_instrument order.instrument)
          ; "legs",
            `List
              [ `Assoc
                  [ "symbol", `String symbol
                  ; "side", `String side
                  ; "qty", `Int order.quantity
                  ; "limit_price_cents", `Int order.price_cents
                  ; (* Wave-3 ratio_spread schema: per-leg filled quantity.
                       Null when the placement response reports 0 (unknown at
                       ack time) — that PRESERVES the Python ledger's legacy
                       full-qty fallback; a real partial/known fill emits the
                       true per-leg count so unequal-leg combos (1x2 ratio
                       spreads) can book per-leg instead of apportioning. *)
                    ( "filled_qty"
                    , if order.filled_quantity > 0
                      then `Int order.filled_quantity
                      else `Null )
                  ]
              ]
          ; "status", `String status
          ; "fill_price_cents", `Int order.price_cents
          ; "filled_quantity", `Int order.filled_quantity
          ; "order_id", `String order.id
          ; "bid_cents", bid_json
          ; "ask_cents", ask_json
          ; "quote_ts", quote_ts_json
          ; "build_sha", build_sha_json ()
          ; "error", `Null
          ]
      in
      Out_channel.with_file path ~append:true ~f:(fun oc ->
        Out_channel.output_string oc (Yojson.Safe.to_string json ^ "\n"))
  with exn ->
    eprintf "[trade_log] append failed (non-fatal): %s\n%!" (Exn.to_string exn)

(** Whether the tap is enabled (SIBYL_DX_TRADE_LOG set and non-empty).
    Lets callers skip work that only exists to feed [append] — e.g. the
    trader's fallback NBBO fetch — without duplicating the env logic. *)
let enabled () : bool =
  match Lazy.force env_path with None | Some "" -> false | Some _ -> true

let append ?book ~(strategy : string)
    ~(order : Sibyl_contract.Instrument.order) () : unit =
  match Lazy.force env_path with
  | None | Some "" -> ()
  | Some path -> append_to ?book ~path ~strategy ~order ()
