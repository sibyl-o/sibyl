(** P&L tracker — accumulates realized/unrealized P&L across trading session.

    Realized P&L: closed quantity × price change × position direction × multiplier.

    This is GROSS realized P&L. Fees are not deducted here — and, as of this
    writing, nowhere: `fill.fee_cents` is constructed as 0 at every site that
    builds a fill (`trader.ml`, `deribit_client.ml`) and is never read back, so
    every number this module produces is pre-fee and nothing downstream makes it
    net. Saying fees are "handled by the exchange" would be a guess; they are
    simply absent, and a strategy judged on these totals is judged before costs.

    Unrealized P&L: computed from positions each cycle (mark_price - avg_cost) * qty.
    Session totals reset on restart; checkpoint persists them. *)

open! Core

type t =
  { mutable session_realized_cents : int
  ; mutable session_unrealized_cents : int
  ; mutable total_fills : int
  ; mutable last_equity_cents : int
  ; mutable peak_equity_cents : int
  ; mutable trough_equity_cents : int
  }

let create ?(initial_equity_cents = 0) () =
  { session_realized_cents = 0
  ; session_unrealized_cents = 0
  ; total_fills = 0
  ; last_equity_cents = initial_equity_cents
  ; peak_equity_cents = initial_equity_cents
  ; trough_equity_cents = initial_equity_cents
  }

(** Gross realized P&L for the part of a fill that closes an existing position.
    A reversal realizes only the old position; its residual is a new opening. *)
let realized_on_fill ~(position : Sibyl_contract.Instrument.position)
    (fill : Sibyl_contract.Instrument.fill) : int =
  let open Sibyl_contract.Instrument in
  let direction = if position.quantity > 0 then 1 else -1 in
  if position.quantity = 0 || side_sign fill.side = direction then 0
  else
    let closed = Int.min (Int.abs position.quantity) fill.quantity in
    let multiplier = match fill.instrument with
      | Option o -> o.multiplier | Future f -> f.multiplier | Binary _ -> 1 in
    (fill.price_cents - position.avg_price_cents) * closed * direction * multiplier

(** Record realized P&L from a fill. *)
let record_fill t ~realized_cents =
  t.session_realized_cents <- t.session_realized_cents + realized_cents;
  t.total_fills <- t.total_fills + 1

(** Update unrealized + equity from current positions.
    Called once per cycle with fresh mark-to-market. *)
let update_mark t ~unrealized_cents ~equity_cents =
  t.session_unrealized_cents <- unrealized_cents;
  t.last_equity_cents <- equity_cents;
  if equity_cents > t.peak_equity_cents then
    t.peak_equity_cents <- equity_cents;
  if equity_cents < t.trough_equity_cents then
    t.trough_equity_cents <- equity_cents

(** Current session drawdown from peak (cents). *)
let drawdown_cents t =
  t.peak_equity_cents - t.last_equity_cents

(** Snapshot for checkpoint persistence. *)
let snapshot t : Yojson.Safe.t =
  `Assoc
    [ ("session_realized_cents", `Int t.session_realized_cents)
    ; ("session_unrealized_cents", `Int t.session_unrealized_cents)
    ; ("total_fills", `Int t.total_fills)
    ; ("last_equity_cents", `Int t.last_equity_cents)
    ; ("peak_equity_cents", `Int t.peak_equity_cents)
    ; ("trough_equity_cents", `Int t.trough_equity_cents)
    ]

(** Restore from checkpoint JSON. *)
let restore t (json : Yojson.Safe.t) =
  let open Yojson.Safe.Util in
  t.session_realized_cents <- json |> member "session_realized_cents" |> to_int;
  t.session_unrealized_cents <- json |> member "session_unrealized_cents" |> to_int;
  t.total_fills <- json |> member "total_fills" |> to_int;
  t.last_equity_cents <- json |> member "last_equity_cents" |> to_int;
  t.peak_equity_cents <- json |> member "peak_equity_cents" |> to_int;
  t.trough_equity_cents <- json |> member "trough_equity_cents" |> to_int
