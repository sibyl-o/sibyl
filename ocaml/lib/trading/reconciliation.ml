(** Position reconciliation — compares local positions with exchange-reported
    positions to detect and optionally correct drift.

    Drift can come from partial fills, exchange corrections, manual trades,
    or network errors causing missed fill confirmations. *)

open! Core
open Sibyl_contract.Instrument

(** A detected mismatch between local and exchange positions. *)
type mismatch =
  { instrument : instrument
  ; local_qty : int
  ; exchange_qty : int
  ; delta_qty : int    (** exchange_qty - local_qty *)
  }
[@@deriving sexp]

(** Compare local positions with exchange-reported positions.
    Returns list of mismatches where quantities disagree. *)
let reconcile ~(local : position list) ~(exchange : position list) : mismatch list =
  (* Build map: instrument → quantity for each side *)
  let local_map =
    List.fold local ~init:[] ~f:(fun acc (p : position) ->
      (p.instrument, p.quantity) :: acc)
  in
  let exchange_map =
    List.fold exchange ~init:[] ~f:(fun acc (p : position) ->
      (p.instrument, p.quantity) :: acc)
  in
  (* All instruments from both sides *)
  let all_instruments =
    (List.map local ~f:(fun p -> p.instrument)
     @ List.map exchange ~f:(fun p -> p.instrument))
    |> List.dedup_and_sort ~compare:compare_instrument
  in
  List.filter_map all_instruments ~f:(fun inst ->
    let local_qty =
      List.Assoc.find local_map inst ~equal:[%compare.equal: instrument]
      |> Option.value ~default:0
    in
    let exchange_qty =
      List.Assoc.find exchange_map inst ~equal:[%compare.equal: instrument]
      |> Option.value ~default:0
    in
    if local_qty = exchange_qty then None
    else
      Some { instrument = inst
           ; local_qty
           ; exchange_qty
           ; delta_qty = exchange_qty - local_qty
           })

(** Generate corrective signals to fix mismatches.
    If [flatten] is true, generates orders to bring local positions in line
    with exchange positions. If false, returns empty list (log-only mode). *)
let report_and_fix ~(mismatches : mismatch list) ~(flatten : bool)
  : Strategy_intf.signal list
  =
  if not flatten then []
  else
    List.filter_map mismatches ~f:(fun mm ->
      if mm.delta_qty = 0 then None
      else
        let side = if mm.delta_qty > 0 then Buy else Sell in
        let qty = Int.abs mm.delta_qty in
        Some Strategy_intf.{ instrument = mm.instrument
                           ; side
                           ; price_cents = 0  (* market order — price TBD *)
                           ; quantity = qty
                           ; reason =
                               sprintf "reconciliation: local=%d exchange=%d delta=%d"
                                 mm.local_qty mm.exchange_qty mm.delta_qty
                           })
