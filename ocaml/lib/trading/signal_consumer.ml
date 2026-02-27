(** Signal consumer — reads Python ML signals from IPC and converts to
    Strategy_intf.signal for the OCaml trading pipeline.

    Reads signals.json written by Python, filters for configured instruments,
    converts side/confidence, and tracks last_processed to avoid re-processing. *)

open! Core
open Sibyl_contract.Instrument

type t =
  { bridge : Sibyl_ipc.Bridge.t
  ; mutable last_processed : string option  (** ISO8601 of last consumed signal *)
  ; default_quantity : int
  ; max_quantity : int
  }

let create bridge ~default_quantity ~max_quantity =
  { bridge; last_processed = None; default_quantity; max_quantity }

(** Extract underlying from an instrument string like "BTC-PERPETUAL" → "BTC". *)
let extract_underlying (s : string) : string =
  match String.lsplit2 s ~on:'-' with
  | Some (prefix, _) -> prefix
  | None -> s

(** Match an ML signal instrument string against subscribed instruments.
    Matches by underlying (e.g., "BTC-PERPETUAL" matches Future with underlying "BTC"). *)
let match_instrument (ml_instrument : string) (instruments : instrument list)
  : instrument option
  =
  let underlying = extract_underlying ml_instrument in
  List.find instruments ~f:(fun inst ->
    String.equal (underlying_of inst) underlying)

(** Convert ML signal side string to OCaml side type. *)
let parse_side (s : string) : side option =
  match String.uppercase s with
  | "BUY" -> Some Buy
  | "SELL" -> Some Sell
  | _ -> None

(** Compute quantity from confidence: scale [0,1] → [1, max_quantity]. *)
let quantity_from_confidence ~default_quantity ~max_quantity (confidence : float) : int =
  if Float.(confidence <= 0.0) then default_quantity
  else
    let scaled = Float.round_nearest (confidence *. Float.of_int max_quantity) in
    Int.max 1 (Int.min max_quantity (Float.to_int scaled))

(** Get mid price for an instrument from orderbooks, or 0 if not found. *)
let mid_for_instrument (instrument : instrument) (orderbooks : orderbook list) : int =
  match List.find orderbooks ~f:(fun ob ->
    [%compare.equal: instrument] ob.instrument instrument) with
  | Some ob -> Option.value (mid_price_cents ob) ~default:0
  | None -> 0

(** Read pending signals, filter to our instruments, convert to strategy signals.
    Only processes signals newer than last_processed timestamp. *)
let consume t ~(instruments : instrument list) ~(orderbooks : orderbook list)
  : Strategy_intf.signal list
  =
  match Sibyl_ipc.Bridge.read_signals t.bridge with
  | Error _ | Ok None -> []
  | Ok (Some queue) ->
    let signals =
      List.filter_map queue.signals ~f:(fun (ml_sig : Sibyl_ipc.Message.ml_signal) ->
        (* Skip if already processed *)
        let dominated =
          match t.last_processed with
          | None -> false
          | Some last_ts ->
            String.(ml_sig.created_at <= last_ts)
        in
        if dominated then None
        else
          (* Match instrument *)
          match match_instrument ml_sig.instrument instruments with
          | None -> None  (* Not one of our instruments *)
          | Some inst ->
            match parse_side ml_sig.side with
            | None -> None  (* Invalid side *)
            | Some side ->
              let price_cents = mid_for_instrument inst orderbooks in
              let quantity =
                quantity_from_confidence
                  ~default_quantity:t.default_quantity
                  ~max_quantity:t.max_quantity
                  ml_sig.confidence
              in
              Some Strategy_intf.{ instrument = inst
                                 ; side
                                 ; price_cents
                                 ; quantity
                                 ; reason =
                                     sprintf "ipc:%s conf=%.2f regime=%d"
                                       ml_sig.source ml_sig.confidence ml_sig.regime
                                 })
    in
    (* Track latest timestamp *)
    (match List.last queue.signals with
     | Some last -> t.last_processed <- Some last.created_at
     | None -> ());
    signals

(** Clear the signal queue after successful execution. *)
let ack t =
  ignore (Sibyl_ipc.Bridge.clear_signals t.bridge : (unit, string) Result.t)

(** Merge native strategy signals with external IPC signals.
    Native signals take priority: if both generate a signal for the same
    instrument, only the native signal is kept. *)
let merge_signals
    ~(native : Strategy_intf.signal list)
    ~(external_ : Strategy_intf.signal list)
  : Strategy_intf.signal list
  =
  let native_instruments =
    List.map native ~f:(fun s -> s.instrument)
    |> List.dedup_and_sort ~compare:compare_instrument
  in
  let filtered_external =
    List.filter external_ ~f:(fun s ->
      not (List.exists native_instruments ~f:(fun ni ->
        [%compare.equal: instrument] ni s.instrument)))
  in
  native @ filtered_external
