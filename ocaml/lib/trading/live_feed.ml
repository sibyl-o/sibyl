(** Live data feed — bridges Deribit WS to paper client.

    Subscribes to Deribit orderbook + ticker channels and:
    1. Injects orderbook snapshots into paper client (for realistic fills)
    2. Tracks spot price for Greeks computation

    This is the bridge that makes paper trading use real market data
    without touching real capital. *)

open! Core
open! Async
open Sibyl_contract.Instrument

type t =
  { deribit : Sibyl_exchange.Deribit_client.connection
  ; paper : Sibyl_exchange.Paper.connection
  ; spot_price : float ref
  }

(** Create a live feed connected to Deribit testnet.
    Returns the feed handle and the Deribit connection (for cleanup). *)
let create ~(paper : Sibyl_exchange.Paper.connection) =
  let%bind result = Sibyl_exchange.Deribit_client.connect () in
  match result with
  | Error e -> return (Error e)
  | Ok deribit ->
    let t =
      { deribit
      ; paper
      ; spot_price = ref 0.0
      }
    in
    return (Ok t)

(** Subscribe to orderbook updates for an instrument.
    Each update is injected into the paper client for fill pricing. *)
let subscribe_orderbook (t : t) (inst : instrument) =
  Sibyl_exchange.Deribit_client.subscribe_orderbook t.deribit inst
    ~f:(fun ob ->
      (* Inject into paper client for realistic fill pricing *)
      Sibyl_exchange.Paper.inject_orderbook t.paper ob;
      (* Update spot price from orderbook mid *)
      match mid_price_cents ob with
      | Some mid -> t.spot_price := Float.of_int mid /. 100.0
      | None -> ())

(** Subscribe to ticker for spot price tracking. *)
let subscribe_ticker (t : t) ~underlying =
  let inst_name = sprintf "%s-PERPETUAL" (String.uppercase underlying) in
  let channel = sprintf "ticker.%s.100ms" inst_name in
  Sibyl_exchange.Deribit_ws.subscribe t.deribit.transport ~channel
    ~f:(fun json ->
      let open Yojson.Safe.Util in
      try
        let last_price = json |> member "last_price" |> to_float in
        t.spot_price := last_price;
        (* Also update the price converter for USD cents conversion *)
        let usd_cents = Float.iround_nearest_exn (last_price *. 100.0) in
        Sibyl_exchange.Deribit_price.update_spot t.deribit.price_conv
          ~underlying ~usd_cents
      with _ -> ())

(** Subscribe to all instruments (orderbook + ticker for underlying). *)
let subscribe (t : t) ~(instruments : instrument list) =
  let%bind () =
    Deferred.List.iter ~how:`Sequential instruments ~f:(fun inst ->
      subscribe_orderbook t inst)
  in
  (* Subscribe to ticker for the underlying (BTC, ETH) *)
  let underlyings =
    List.dedup_and_sort ~compare:String.compare
      (List.map instruments ~f:underlying_of)
  in
  let%bind () =
    Deferred.List.iter ~how:`Sequential underlyings ~f:(fun underlying ->
      subscribe_ticker t ~underlying)
  in
  return ()

(** Current spot price. *)
let spot_price (t : t) : float = !(t.spot_price)

(** Disconnect from Deribit. *)
let disconnect (t : t) =
  Sibyl_exchange.Deribit_client.disconnect t.deribit
