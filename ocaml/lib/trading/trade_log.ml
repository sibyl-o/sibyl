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
    Phase-5 fill-sim supersession. *)
open! Core

let env_path : string option Lazy.t = lazy (Sys.getenv "SIBYL_DX_TRADE_LOG")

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

let append_to ~(path : string) ~(strategy : string)
    ~(order : Sibyl_contract.Instrument.order) : unit =
  try
    match status_string order.status with
    | None -> ()
    | Some status ->
      let side = match order.side with Buy -> "buy" | Sell -> "sell" in
      let symbol = symbol_of_instrument order.instrument in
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
                  ]
              ]
          ; "status", `String status
          ; "fill_price_cents", `Int order.price_cents
          ; "filled_quantity", `Int order.filled_quantity
          ; "order_id", `String order.id
          ; "error", `Null
          ]
      in
      Out_channel.with_file path ~append:true ~f:(fun oc ->
        Out_channel.output_string oc (Yojson.Safe.to_string json ^ "\n"))
  with exn ->
    eprintf "[trade_log] append failed (non-fatal): %s\n%!" (Exn.to_string exn)

let append ~(strategy : string) ~(order : Sibyl_contract.Instrument.order) : unit =
  match Lazy.force env_path with
  | None | Some "" -> ()
  | Some path -> append_to ~path ~strategy ~order
