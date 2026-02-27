(** Execution slippage tracker — measures signal price vs fill price.

    Tracks the difference between what the strategy expected to pay and
    what the exchange actually filled at.  Positive slippage always means
    worse execution:

    - BUY:  slippage_cents = actual - expected   (overpaid)
    - SELL: slippage_cents = expected - actual    (undersold)
    - slippage_bps = |slippage_cents| / expected_cents * 10_000

    Rolling-window ring buffer (default 200 records) with O(1) enqueue
    and amortized O(1) eviction. *)

open! Core
open Sibyl_contract.Instrument

(** A single slippage observation. *)
type slip_record =
  { instrument : string
  ; side : side
  ; expected_cents : int
  ; actual_cents : int
  ; slippage_cents : int  (** Signed: positive = worse execution *)
  ; slippage_bps : float  (** |slippage_cents| / expected_cents * 10_000 *)
  ; at : Time_ns.t
  }

type t =
  { window : int
  ; records : slip_record Queue.t
  ; mutable total_records : int
  ; mutable total_slippage_cents : int  (** Cumulative signed slippage *)
  }

(** Create a new slippage tracker with a rolling window of [window] records. *)
let create ?(window = 200) () =
  { window
  ; records = Queue.create ()
  ; total_records = 0
  ; total_slippage_cents = 0
  }

(** Record execution slippage by comparing a signal's expected price to
    the actual fill price.  Evicts the oldest record when the window is
    full and updates cumulative totals. *)
let record t ~(signal : Strategy_intf.signal) ~(fill : fill) =
  let expected = signal.price_cents in
  let actual = fill.price_cents in
  let slippage_cents =
    match fill.side with
    | Buy  -> actual - expected
    | Sell -> expected - actual
  in
  let slippage_bps =
    if expected = 0 then 0.0
    else Float.of_int (Int.abs slippage_cents) /. Float.of_int expected *. 10_000.0
  in
  let r =
    { instrument = instrument_to_string fill.instrument
    ; side = fill.side
    ; expected_cents = expected
    ; actual_cents = actual
    ; slippage_cents
    ; slippage_bps
    ; at = Time_ns.now ()
    }
  in
  Queue.enqueue t.records r;
  t.total_records <- t.total_records + 1;
  t.total_slippage_cents <- t.total_slippage_cents + slippage_cents;
  (* Evict oldest records beyond window *)
  while Queue.length t.records > t.window do
    let old = Queue.dequeue_exn t.records in
    t.total_slippage_cents <- t.total_slippage_cents - old.slippage_cents
  done

(** Mean slippage in basis points over the current window.
    Returns 0.0 if no records. *)
let mean_slippage_bps t =
  let n = Queue.length t.records in
  if n = 0 then 0.0
  else begin
    let sum =
      Queue.fold t.records ~init:0.0 ~f:(fun acc r -> acc +. r.slippage_bps)
    in
    sum /. Float.of_int n
  end

(** Worst (maximum) slippage in basis points in the current window.
    Returns 0.0 if no records. *)
let worst_slippage_bps t =
  if Queue.is_empty t.records then 0.0
  else
    Queue.fold t.records ~init:0.0 ~f:(fun acc r ->
      Float.max acc r.slippage_bps)

(** Mean slippage in basis points filtered to a single side.
    Returns 0.0 if no matching records. *)
let mean_by_side t side =
  let sum, n =
    Queue.fold t.records ~init:(0.0, 0) ~f:(fun (s, c) r ->
      if equal_side r.side side then (s +. r.slippage_bps, c + 1)
      else (s, c))
  in
  if n = 0 then 0.0 else sum /. Float.of_int n

(** Number of records currently in the window. *)
let count t = Queue.length t.records

(** JSON snapshot of current slippage statistics. *)
let snapshot t : Yojson.Safe.t =
  `Assoc
    [ ("mean_bps", `Float (mean_slippage_bps t))
    ; ("worst_bps", `Float (worst_slippage_bps t))
    ; ("count", `Int (count t))
    ; ("total_slippage_cents", `Int t.total_slippage_cents)
    ; ("buy_mean_bps", `Float (mean_by_side t Buy))
    ; ("sell_mean_bps", `Float (mean_by_side t Sell))
    ]
