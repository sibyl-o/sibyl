(** Order lifecycle tracker — tracks orders from submission through fill/cancel/stale.

    Maintains a Hashtbl keyed by order ID with state transitions:
    - Submitted → Filled   (on exchange confirmation)
    - Submitted → Cancelled (on cancel ack or reject)
    - Submitted → Stale    (on sweep when age > threshold)

    Counters for fill rate computation and eviction of completed entries
    when the table exceeds max_tracked.

    Snapshot/restore for crash recovery (JSON via Yojson). *)

open! Core
open Sibyl_contract.Instrument

(** {1 Types} *)

type order_state =
  | Submitted of { at : Time_ns.Alternate_sexp.t; signal_reason : string }
  | Filled of { at : Time_ns.Alternate_sexp.t; fill_price_cents : int; fill_quantity : int }
  | Cancelled of { at : Time_ns.Alternate_sexp.t; reason : string }
  | Stale of { submitted_at : Time_ns.Alternate_sexp.t; detected_at : Time_ns.Alternate_sexp.t }
[@@deriving sexp]

type tracked_order =
  { order_id : string
  ; instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; mutable state : order_state
  }

type stale_order =
  { order_id : string
  ; instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; age_s : float
  }

type config =
  { stale_threshold_s : float    (** Default 30.0 *)
  ; max_tracked : int            (** Default 500 *)
  }
[@@deriving sexp]

let default_config = { stale_threshold_s = 30.0; max_tracked = 500 }

type t =
  { config : config
  ; orders : (string, tracked_order) Hashtbl.t
  ; mutable total_submitted : int
  ; mutable total_filled : int
  ; mutable total_cancelled : int
  ; mutable total_stale : int
  }

(** {1 Internal helpers} *)

(** Timestamp of a completed (non-Submitted) order state. *)
let completed_timestamp = function
  | Filled { at; _ } -> Some at
  | Cancelled { at; _ } -> Some at
  | Stale { detected_at; _ } -> Some detected_at
  | Submitted _ -> None

(** Evict oldest completed entries when table exceeds max_tracked.
    Never evicts Submitted (in-flight) entries. *)
let evict_old t =
  if Hashtbl.length t.orders > t.config.max_tracked then begin
    let completed =
      Hashtbl.fold t.orders ~init:[] ~f:(fun ~key ~data acc ->
        match completed_timestamp data.state with
        | Some ts -> (key, ts) :: acc
        | None -> acc)
    in
    let sorted =
      List.sort completed ~compare:(fun (_, t1) (_, t2) ->
        Time_ns.compare t1 t2)
    in
    let excess = Hashtbl.length t.orders - t.config.max_tracked in
    let to_remove = List.take sorted excess in
    List.iter to_remove ~f:(fun (key, _) ->
      Hashtbl.remove t.orders key)
  end

(** {1 Public API} *)

(** Create a new order tracker with optional config. *)
let create ?(config = default_config) () =
  { config
  ; orders = Hashtbl.create (module String)
  ; total_submitted = 0
  ; total_filled = 0
  ; total_cancelled = 0
  ; total_stale = 0
  }

(** Submit an order — adds entry in Submitted state. *)
let submit t ~order_id ~instrument ~side ~price_cents ~quantity ~reason =
  let now = Time_ns.now () in
  let entry =
    { order_id
    ; instrument
    ; side
    ; price_cents
    ; quantity
    ; state = Submitted { at = now; signal_reason = reason }
    }
  in
  Hashtbl.set t.orders ~key:order_id ~data:entry;
  t.total_submitted <- t.total_submitted + 1;
  evict_old t

(** Confirm a fill. Transitions Submitted → Filled, increments counter.
    Silently ignores unknown or already-completed order IDs. *)
let confirm_fill t ~order_id ~fill_price_cents ~fill_quantity =
  match Hashtbl.find t.orders order_id with
  | Some entry ->
    (match entry.state with
     | Submitted _ ->
       let now = Time_ns.now () in
       entry.state <- Filled { at = now; fill_price_cents; fill_quantity };
       t.total_filled <- t.total_filled + 1
     | Filled _ | Cancelled _ | Stale _ -> ())
  | None -> ()

(** Mark an order as cancelled. Transitions Submitted → Cancelled, increments counter.
    Silently ignores unknown or already-completed order IDs. *)
let mark_cancelled t ~order_id ~reason =
  match Hashtbl.find t.orders order_id with
  | Some entry ->
    (match entry.state with
     | Submitted _ ->
       let now = Time_ns.now () in
       entry.state <- Cancelled { at = now; reason };
       t.total_cancelled <- t.total_cancelled + 1
     | Filled _ | Cancelled _ | Stale _ -> ())
  | None -> ()

(** Sweep for stale orders — any Submitted older than stale_threshold_s.
    Transitions each to Stale and returns the list. *)
let sweep_stale t =
  let now = Time_ns.now () in
  Hashtbl.fold t.orders ~init:[] ~f:(fun ~key:_ ~data acc ->
    match data.state with
    | Submitted { at = submitted_at; _ } ->
      let age = Time_ns.Span.to_sec (Time_ns.diff now submitted_at) in
      if Float.(age >= t.config.stale_threshold_s) then begin
        data.state <- Stale { submitted_at; detected_at = now };
        t.total_stale <- t.total_stale + 1;
        { order_id = data.order_id
        ; instrument = data.instrument
        ; side = data.side
        ; price_cents = data.price_cents
        ; quantity = data.quantity
        ; age_s = age
        } :: acc
      end else acc
    | Filled _ | Cancelled _ | Stale _ -> acc)

(** Count of orders still in Submitted (in-flight) state. *)
let in_flight_count t =
  Hashtbl.count t.orders ~f:(fun entry ->
    match entry.state with
    | Submitted _ -> true
    | Filled _ | Cancelled _ | Stale _ -> false)

(** Fill rate = total_filled / total_submitted. Returns 0.0 if no submissions. *)
let fill_rate t =
  if t.total_submitted = 0 then 0.0
  else Float.of_int t.total_filled /. Float.of_int t.total_submitted

(** {1 Snapshot / Restore} *)

(** Serialize counters and in-flight orders to JSON for crash recovery. *)
let snapshot t : Yojson.Safe.t =
  let in_flight =
    Hashtbl.fold t.orders ~init:[] ~f:(fun ~key:_ ~data acc ->
      match data.state with
      | Submitted { at; signal_reason } ->
        let entry : Yojson.Safe.t =
          `Assoc
            [ ("order_id", `String data.order_id)
            ; ("instrument", yojson_of_instrument data.instrument)
            ; ("side", yojson_of_side data.side)
            ; ("price_cents", `Int data.price_cents)
            ; ("quantity", `Int data.quantity)
            ; ("submitted_at_ns", `String (Int63.to_string (Time_ns.to_int63_ns_since_epoch at)))
            ; ("signal_reason", `String signal_reason)
            ]
        in
        entry :: acc
      | Filled _ | Cancelled _ | Stale _ -> acc)
  in
  `Assoc
    [ ("total_submitted", `Int t.total_submitted)
    ; ("total_filled", `Int t.total_filled)
    ; ("total_cancelled", `Int t.total_cancelled)
    ; ("total_stale", `Int t.total_stale)
    ; ("in_flight_count", `Int (in_flight_count t))
    ; ("in_flight", `List in_flight)
    ]

(** Restore counters and in-flight orders from JSON checkpoint.
    Silently ignores malformed data. *)
let restore t (json : Yojson.Safe.t) =
  match json with
  | `Assoc fields ->
    let get_int key =
      match List.Assoc.find fields ~equal:String.equal key with
      | Some (`Int i) -> Some i | _ -> None
    in
    Option.iter (get_int "total_submitted") ~f:(fun v ->
      t.total_submitted <- v);
    Option.iter (get_int "total_filled") ~f:(fun v ->
      t.total_filled <- v);
    Option.iter (get_int "total_cancelled") ~f:(fun v ->
      t.total_cancelled <- v);
    Option.iter (get_int "total_stale") ~f:(fun v ->
      t.total_stale <- v);
    (match List.Assoc.find fields ~equal:String.equal "in_flight" with
     | Some (`List entries) ->
       List.iter entries ~f:(fun entry ->
         match entry with
         | `Assoc efields ->
           (try
              let get_s k =
                match List.Assoc.find_exn efields ~equal:String.equal k with
                | `String s -> s | _ -> failwith "not string"
              in
              let get_i k =
                match List.Assoc.find_exn efields ~equal:String.equal k with
                | `Int i -> i | _ -> failwith "not int"
              in
              let get_json k = List.Assoc.find_exn efields ~equal:String.equal k in
              let order_id = get_s "order_id" in
              let instrument = instrument_of_yojson (get_json "instrument") in
              let side = side_of_yojson (get_json "side") in
              let price_cents = get_i "price_cents" in
              let quantity = get_i "quantity" in
              let submitted_at_ns = Int63.of_string (get_s "submitted_at_ns") in
              let at = Time_ns.of_int63_ns_since_epoch submitted_at_ns in
              let signal_reason =
                match List.Assoc.find efields ~equal:String.equal "signal_reason" with
                | Some (`String s) -> s | _ -> ""
              in
              let tracked =
                { order_id; instrument; side; price_cents; quantity
                ; state = Submitted { at; signal_reason }
                }
              in
              Hashtbl.set t.orders ~key:order_id ~data:tracked
            with _ -> ())
         | _ -> ())
     | _ -> ())
  | _ -> ()
