(** PIN estimator — Probability of Informed Trading.

    Tracks buyer/seller-initiated trades in rolling buckets and estimates
    the probability of informed order flow. When PIN > threshold, market
    makers should pause quoting to avoid adverse selection.

    Uses VPIN approximation: PIN ~ |V_buy - V_sell| / (V_buy + V_sell)
    with Lee-Ready trade classification.

    Reference: Easley, Kiefer, O'Hara, Paperman (1996),
    "Liquidity, Information, and Infrequently Traded Stocks". *)

open! Core
open Sibyl_contract.Instrument

type config =
  { window : int            (** Rolling window size in buckets, default 50 *)
  ; bucket_size : int       (** Trades per bucket, default 20 *)
  ; pin_threshold : float   (** Pause threshold, default 0.30 *)
  ; min_observations : int  (** Min trades before estimating, default 100 *)
  }
[@@deriving sexp]

let default_config =
  { window = 50; bucket_size = 20; pin_threshold = 0.30; min_observations = 100 }

type bucket =
  { buys : int
  ; sells : int
  }

type t =
  { config : config
  ; buckets : bucket Queue.t
  ; mutable current_buys : int
  ; mutable current_sells : int
  ; mutable current_bucket_trades : int
  ; mutable total_trades : int
  ; mutable pin : float option
  ; mutable last_price_cents : int option
  }

(** Create a new PIN estimator. *)
let create ?(config = default_config) () =
  { config
  ; buckets = Queue.create ()
  ; current_buys = 0
  ; current_sells = 0
  ; current_bucket_trades = 0
  ; total_trades = 0
  ; pin = None
  ; last_price_cents = None
  }

(** Lee-Ready trade classification.

    Classifies a trade as buyer- or seller-initiated using the quote
    midpoint test with tick-rule fallback:
    - price > mid  -> Buy  (aggressor bought from ask)
    - price < mid  -> Sell (aggressor sold to bid)
    - price = mid  -> tick rule based on last_price_cents
    - no prior     -> Buy  (default) *)
let classify_trade t ~(fill : fill) ~mid_cents =
  let result =
    if fill.price_cents > mid_cents then `Buy
    else if fill.price_cents < mid_cents then `Sell
    else
      (* At midpoint — fall back to tick rule *)
      match t.last_price_cents with
      | Some lp ->
        if fill.price_cents > lp then `Buy
        else if fill.price_cents < lp then `Sell
        else `Buy (* zero tick — default to buy *)
      | None -> `Buy
  in
  t.last_price_cents <- Some fill.price_cents;
  result

(** Compute PIN from completed buckets using VPIN approximation.

    PIN = |total_buys - total_sells| / (total_buys + total_sells)
    Returns None if insufficient observations. *)
let compute_pin t =
  if t.total_trades < t.config.min_observations then None
  else
    let total_buys = ref 0 in
    let total_sells = ref 0 in
    Queue.iter t.buckets ~f:(fun b ->
      total_buys := !total_buys + b.buys;
      total_sells := !total_sells + b.sells);
    let tb = !total_buys in
    let ts = !total_sells in
    if tb + ts = 0 then Some 0.0
    else
      let raw =
        Float.of_int (Int.abs (tb - ts)) /. Float.of_int (tb + ts)
      in
      Some (Float.clamp_exn raw ~min:0.0 ~max:1.0)

(** Process a trade: classify, accumulate into current bucket, roll when full. *)
let update t ~(fill : fill) ~mid_cents =
  let classification = classify_trade t ~fill ~mid_cents in
  (match classification with
   | `Buy -> t.current_buys <- t.current_buys + 1
   | `Sell -> t.current_sells <- t.current_sells + 1);
  t.current_bucket_trades <- t.current_bucket_trades + 1;
  t.total_trades <- t.total_trades + 1;
  (* Check if current bucket is full *)
  if t.current_bucket_trades >= t.config.bucket_size then begin
    Queue.enqueue t.buckets { buys = t.current_buys; sells = t.current_sells };
    t.current_buys <- 0;
    t.current_sells <- 0;
    t.current_bucket_trades <- 0;
    (* Evict oldest buckets beyond window *)
    while Queue.length t.buckets > t.config.window do
      ignore (Queue.dequeue_exn t.buckets : bucket)
    done;
    (* Recompute cached PIN *)
    t.pin <- compute_pin t
  end

(** Current cached PIN estimate. *)
let pin t = t.pin

(** Whether market makers should pause quoting due to informed flow. *)
let should_pause t =
  match t.pin with
  | Some p -> Float.(p >= t.config.pin_threshold)
  | None -> false

(** Total trades processed so far. *)
let n_trades t = t.total_trades

(** Number of completed buckets in the rolling window. *)
let n_buckets t = Queue.length t.buckets

(** Serialize state to JSON for checkpointing. *)
let snapshot t : Yojson.Safe.t =
  `Assoc
    [ ("total_trades", `Int t.total_trades)
    ; ( "pin"
      , match t.pin with
        | Some v -> `Float v
        | None -> `Null )
    ; ( "buckets"
      , `List
          (Queue.to_list t.buckets
           |> List.map ~f:(fun b -> `List [ `Int b.buys; `Int b.sells ])) )
    ; ( "last_price_cents"
      , match t.last_price_cents with
        | Some v -> `Int v
        | None -> `Null )
    ]

(** Restore state from a JSON snapshot. *)
let restore t (json : Yojson.Safe.t) =
  match json with
  | `Assoc fields ->
    (* Restore buckets *)
    let bucket_list =
      match List.Assoc.find fields ~equal:String.equal "buckets" with
      | Some (`List items) ->
        List.filter_map items ~f:(fun item ->
          match item with
          | `List [ `Int buys; `Int sells ] -> Some { buys; sells }
          | _ -> None)
      | _ -> []
    in
    Queue.clear t.buckets;
    List.iter bucket_list ~f:(fun b -> Queue.enqueue t.buckets b);
    (* Restore total_trades *)
    (match List.Assoc.find fields ~equal:String.equal "total_trades" with
     | Some (`Int n) -> t.total_trades <- n
     | _ -> ());
    (* Restore last_price_cents *)
    (match List.Assoc.find fields ~equal:String.equal "last_price_cents" with
     | Some (`Int v) -> t.last_price_cents <- Some v
     | Some `Null -> t.last_price_cents <- None
     | _ -> ());
    (* Recompute PIN from restored buckets *)
    t.pin <- compute_pin t
  | _ -> ()
