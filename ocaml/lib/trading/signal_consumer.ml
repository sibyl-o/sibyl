(** Signal consumer — reads Python ML signals from IPC and converts to
    Strategy_intf.signal for the OCaml trading pipeline.

    Reads signals.json written by Python, filters for configured instruments,
    converts side/confidence, and tracks last_processed to avoid re-processing. *)

open! Core
open Sibyl_contract.Instrument

type t =
  { bridge : Sibyl_ipc.Bridge.t
  ; mutable last_processed : Time_ns.t option
  ; default_quantity : int
  ; max_quantity : int
  ; max_age_s : float
  }

let create ?(max_age_s = Sibyl_ipc.Signal_admission.default_max_age_s)
    bridge ~default_quantity ~max_quantity =
  Sibyl_ipc.Signal_admission.validate_max_age_s max_age_s;
  if default_quantity <= 0 || max_quantity < default_quantity then
    invalid_arg "signal quantities must satisfy 0 < default_quantity <= max_quantity";
  { bridge; last_processed = None; default_quantity; max_quantity; max_age_s }

(** The only wire alias is the final perpetual suffix. Never collapse a dated
    future or option into its underlying. Canonical strings omit exchange (and
    some specification fields), so multiple distinct matches are refused. *)
let canonical_wire_symbol value =
  match String.chop_suffix value ~suffix:"-PERPETUAL" with
  | Some root -> root ^ "-PERP"
  | None -> value

let match_instrument ml_instrument instruments =
  match List.filter instruments ~f:(fun inst ->
          let symbol = match inst with
            | Future { expiry = Perpetual; _ } -> canonical_wire_symbol ml_instrument
            | _ -> ml_instrument in
          String.equal symbol (instrument_to_string inst))
        |> List.dedup_and_sort ~compare:compare_instrument with
  | [Option spec] when spec.strike_cents % 100 <> 0 -> None
    (* instrument_to_string truncates fractional-dollar strikes. The legacy
       wire symbol cannot faithfully identify even a lone such option. *)
  | [inst] -> Some inst
  | _ -> None

let parse_side = Sibyl_ipc.Signal_admission.parse_side

(** Compute quantity from confidence: scale [0,1] → [1, max_quantity]. *)
let quantity_from_confidence ~default_quantity ~max_quantity (confidence : float) : int =
  if Float.(confidence <= 0.0) then default_quantity
  else
    let scaled = Float.round_nearest (confidence *. Float.of_int max_quantity) in
    (* Avoid conversion overflow when a configured integer rounds upward as
       a float; the validated integer itself is already the desired bound. *)
    if Float.(scaled >= Float.of_int max_quantity) then max_quantity
    else Int.max 1 (Float.to_int scaled)

(** Get mid price for an instrument from orderbooks, or 0 if not found. *)
let mid_for_instrument (instrument : instrument) (orderbooks : orderbook list) : int =
  match List.find orderbooks ~f:(fun ob ->
    [%compare.equal: instrument] ob.instrument instrument) with
  | Some ob -> Option.value (mid_price_cents ob) ~default:0
  | None -> 0

(** Read pending signals, filter to our instruments, convert to strategy signals.
    Only processes signals newer than last_processed timestamp. *)
let consume ?(now = Time_ns.now ()) t ~(instruments : instrument list)
    ~(orderbooks : orderbook list) : Strategy_intf.signal list =
  match Sibyl_ipc.Bridge.read_signals t.bridge with
  | Error _ | Ok None -> []
  | Ok (Some queue) ->
    let admitted = Sibyl_ipc.Signal_admission.admit_queue ~now ~max_age_s:t.max_age_s queue in
    (* Compare every member against the watermark at batch start. Updating it
       inside the map would drop other instruments sharing this timestamp. *)
    let converted = List.filter_map admitted ~f:(fun accepted ->
      let dominated = Option.exists t.last_processed ~f:(fun last ->
        Time_ns.(accepted.created_at <= last)) in
      if dominated then None
      else match match_instrument accepted.signal.instrument instruments with
        | None -> None
        | Some instrument ->
          let ml_sig = accepted.signal in
          let signal = Strategy_intf.
            { instrument; side = accepted.side
            ; price_cents = mid_for_instrument instrument orderbooks
            ; quantity = quantity_from_confidence
                ~default_quantity:t.default_quantity ~max_quantity:t.max_quantity ml_sig.confidence
            ; reason = sprintf "ipc:%s conf=%.2f regime=%d"
                ml_sig.source ml_sig.confidence ml_sig.regime } in
          Some (accepted.created_at, signal)) in
    t.last_processed <- List.fold converted ~init:t.last_processed
      ~f:(fun prior (stamp, _) -> Some (Option.value_map prior ~default:stamp
        ~f:(fun old -> if Time_ns.(stamp > old) then stamp else old)));
    List.map converted ~f:snd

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
