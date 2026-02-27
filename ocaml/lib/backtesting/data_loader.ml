(** Data loader — loads or generates backtest timelines.

    Supports two sources:
    - JSON files with chronologically ordered snapshots
    - Synthetic GBM random-walk timelines for testing *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_exchange.Backtest

(* ------------------------------------------------------------------ *)
(* JSON loading                                                        *)
(* ------------------------------------------------------------------ *)

(** Parse an instrument string. If it contains "-PERP", treat as a perpetual
    future; otherwise use the string as the underlying of a perpetual. *)
let parse_instrument_string (s : string) : instrument =
  if String.is_substring s ~substring:"-PERP"
  then
    let underlying =
      match String.lsplit2 s ~on:'-' with
      | Some (u, _) -> u
      | None -> s
    in
    Future
      { underlying
      ; expiry = Perpetual
      ; multiplier = 1
      ; tick_size_cents = 1
      ; exchange = Deribit
      }
  else
    Future
      { underlying = s
      ; expiry = Perpetual
      ; multiplier = 1
      ; tick_size_cents = 1
      ; exchange = Deribit
      }

(** Parse a JSON array of [price, quantity] pairs into levels. *)
let parse_levels (json : Yojson.Safe.t) : (level list, string) Result.t =
  let open Yojson.Safe.Util in
  try
    let levels =
      to_list json
      |> List.filter_map ~f:(fun pair ->
        match to_list pair with
        | [ price_json; qty_json ] ->
          let price_cents = to_int price_json in
          let quantity = to_int qty_json in
          Some { price_cents; quantity }
        | _ -> None)
    in
    Ok levels
  with
  | exn -> Error (sprintf "parse_levels: %s" (Exn.to_string exn))

(** Parse a single orderbook JSON object. *)
let parse_orderbook_json (json : Yojson.Safe.t) (time : Time_ns.t)
  : (orderbook, string) Result.t =
  let open Yojson.Safe.Util in
  try
    let inst_str = json |> member "instrument" |> to_string in
    let instrument = parse_instrument_string inst_str in
    let bids_result = parse_levels (json |> member "bids") in
    let asks_result = parse_levels (json |> member "asks") in
    match bids_result, asks_result with
    | Ok bids, Ok asks ->
      Ok { instrument; bids; asks; timestamp = time }
    | Error e, _ | _, Error e ->
      Error (sprintf "parse orderbook for %s: %s" inst_str e)
  with
  | exn -> Error (sprintf "parse_orderbook_json: %s" (Exn.to_string exn))

(** Parse a single snapshot JSON object. *)
let parse_snapshot_json (json : Yojson.Safe.t) : (snapshot, string) Result.t =
  let open Yojson.Safe.Util in
  try
    let time_ns = json |> member "time_ns" |> to_int in
    let time = Time_ns.of_int_ns_since_epoch time_ns in
    let spot_price = json |> member "spot_price" |> to_float in
    let obs_json = json |> member "orderbooks" |> to_list in
    let obs_results = List.map obs_json ~f:(fun ob_json ->
      parse_orderbook_json ob_json time)
    in
    let errors = List.filter_map obs_results ~f:(function
      | Error e -> Some e
      | Ok _ -> None)
    in
    match errors with
    | e :: _ -> Error e
    | [] ->
      let orderbooks = List.filter_map obs_results ~f:(function
        | Ok ob -> Some ob
        | Error _ -> None)
      in
      Ok { time; orderbooks; spot_price }
  with
  | exn -> Error (sprintf "parse_snapshot_json: %s" (Exn.to_string exn))

(** Load a timeline from a JSON file.

    Expected format: JSON array of objects:
    {[
      [
        {
          "time_ns": 1000000000,
          "spot_price": 95000.0,
          "orderbooks": [
            {
              "instrument": "BTC-PERP",
              "bids": [[9499000, 10], [9498000, 10]],
              "asks": [[9501000, 10], [9502000, 10]]
            }
          ]
        }
      ]
    ]} *)
let load_json (path : string) : (timeline, string) Result.t =
  try
    let contents = In_channel.read_all path in
    let json = Yojson.Safe.from_string contents in
    let snapshots_json = Yojson.Safe.Util.to_list json in
    let results = List.map snapshots_json ~f:parse_snapshot_json in
    let errors = List.filter_map results ~f:(function
      | Error e -> Some e
      | Ok _ -> None)
    in
    match errors with
    | e :: _ -> Error (sprintf "load_json %s: %s" path e)
    | [] ->
      let snapshots = List.filter_map results ~f:(function
        | Ok s -> Some s
        | Error _ -> None)
      in
      Ok (Array.of_list snapshots)
  with
  | Sys_error e -> Error (sprintf "load_json: %s" e)
  | Yojson.Json_error e -> Error (sprintf "load_json: JSON parse error: %s" e)
  | exn -> Error (sprintf "load_json: %s" (Exn.to_string exn))

(* ------------------------------------------------------------------ *)
(* Synthetic timeline generation                                       *)
(* ------------------------------------------------------------------ *)

(** Box-Muller Gaussian: returns a standard normal variate.
    Uses [Random.float] — caller should seed as desired. *)
let gaussian () =
  let u1 = Random.float 1.0 in
  let u2 = Random.float 1.0 in
  (* Guard against log(0) *)
  let u1 = Float.max u1 1e-10 in
  Float.sqrt (-2.0 *. Float.log u1) *. Float.cos (2.0 *. Float.pi *. u2)

(** Create a synthetic timeline for testing.

    Generates a GBM (geometric Brownian motion) random walk with the given
    parameters. Produces [n_snapshots] snapshots, each 1 second apart,
    starting from epoch.

    The orderbook has 5 bid levels and 5 ask levels, each with quantity 10.
    The spread is centered on the mid price. *)
let synthetic_timeline
    ~(instrument : instrument)
    ~(n_snapshots : int)
    ~(start_price_cents : int)
    ~(vol_per_step : float)
    ~(spread_cents : int)
  : timeline
  =
  let tick = Int.max 1 (spread_cents / 5) in
  let half_spread = spread_cents / 2 in
  let mid = ref start_price_cents in
  Array.init n_snapshots ~f:(fun i ->
    (* GBM step *)
    if i > 0
    then begin
      let change =
        Float.iround_nearest_exn
          (Float.of_int !mid *. vol_per_step *. gaussian ())
      in
      mid := Int.max 1 (!mid + change)
    end;
    let current_mid = !mid in
    let best_bid = current_mid - half_spread in
    let best_ask = current_mid + half_spread in
    let bids =
      List.init 5 ~f:(fun j ->
        { price_cents = Int.max 1 (best_bid - (j * tick)); quantity = 10 })
    in
    let asks =
      List.init 5 ~f:(fun j ->
        { price_cents = best_ask + (j * tick); quantity = 10 })
    in
    let time = Time_ns.add Time_ns.epoch (Time_ns.Span.of_int_ns (i * 1_000_000_000)) in
    let ob =
      { instrument
      ; bids
      ; asks
      ; timestamp = time
      }
    in
    let spot_price = Float.of_int current_mid /. 100.0 in
    { time; orderbooks = [ ob ]; spot_price })
