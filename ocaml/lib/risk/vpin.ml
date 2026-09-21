(** Volume-synchronized Probability of Informed Trading (VPIN).

    Measures order flow toxicity via fixed-volume bucket imbalance.
    High VPIN → informed traders active → suppress new entries.

    Supports two volume classification modes:
    - Tick rule: trades tagged with side directly
    - BVC: Bulk Volume Classification via Phi(dP/sigma) *)

open! Core
open Sibyl_contract.Instrument

type config =
  { bucket_volume : int         (** Contracts per bucket, default 100 *)
  ; n_buckets : int             (** Rolling window size, default 50 *)
  ; toxicity_threshold : float  (** Block above this VPIN, default 0.7 *)
  ; scale_threshold : float     (** Scale down above this, default 0.5 *)
  ; min_scale : float           (** Minimum scale factor, default 0.3 *)
  }
[@@deriving sexp]

let default_config =
  { bucket_volume = 100
  ; n_buckets = 50
  ; toxicity_threshold = 0.7
  ; scale_threshold = 0.5
  ; min_scale = 0.3
  }

type check_result =
  { approved : bool
  ; vpin : float
  ; reason : string
  ; scale : float
  }

(** BVC classifier — estimate buy/sell volume from price changes. *)
module Bvc = struct
  type t =
    { vol_window : int
    ; mutable price_changes : float array
    ; mutable write_idx : int
    ; mutable count : int
    ; mutable sigma : float
    }

  let create ~vol_window =
    { vol_window
    ; price_changes = Array.create ~len:vol_window 0.0
    ; write_idx = 0
    ; count = 0
    ; sigma = 0.0
    }

  let update_vol t ~price_change =
    t.price_changes.(t.write_idx) <- price_change;
    t.write_idx <- (t.write_idx + 1) mod t.vol_window;
    t.count <- Int.min (t.count + 1) t.vol_window;
    (* Compute sigma = std of price changes *)
    if t.count > 1 then (
      let n = Float.of_int t.count in
      let sum = ref 0.0 in
      let sum_sq = ref 0.0 in
      for i = 0 to t.count - 1 do
        let v = t.price_changes.(i) in
        sum := !sum +. v;
        sum_sq := !sum_sq +. (v *. v)
      done;
      let mean = !sum /. n in
      let var = (!sum_sq /. n) -. (mean *. mean) in
      t.sigma <- Float.sqrt (Float.max 0.0 var))

  (** Complementary error function approximation.
      Uses Abramowitz & Stegun 7.1.26 (max error ~1.5e-7). *)
  let erfc x =
    let a1 = 0.254829592 in
    let a2 = -0.284496736 in
    let a3 = 1.421413741 in
    let a4 = -1.453152027 in
    let a5 = 1.061405429 in
    let p  = 0.3275911 in
    let ax = Float.abs x in
    let t = 1.0 /. (1.0 +. p *. ax) in
    let y = (((((a5 *. t +. a4) *. t) +. a3) *. t +. a2) *. t +. a1) *. t
            *. Float.exp (-.(ax *. ax)) in
    (* y = erfc(|x|). For x >= 0, erfc(x) = y. For x < 0, erfc(x) = 2 - y. *)
    if Float.(x >= 0.0) then y else 2.0 -. y

  (** Classify volume into (buy_vol, sell_vol) using BVC.
      buy_fraction = Phi(dP / sigma) = 0.5 * erfc(-dP / (sigma * sqrt(2))) *)
  let classify t ~price_change ~volume =
    if Float.(t.sigma <= 0.0) || t.count < 2 then
      (* Can't classify — split 50/50 *)
      let half = Float.of_int volume /. 2.0 in
      (half, half)
    else
      let z = price_change /. t.sigma in
      (* Phi(z) = 0.5 * erfc(-z / sqrt(2)) *)
      let buy_frac = 0.5 *. erfc (-.z /. Float.sqrt 2.0) in
      let vol_f = Float.of_int volume in
      (buy_frac *. vol_f, (1.0 -. buy_frac) *. vol_f)
end

type classification = Tick | Bvc_mode of Bvc.t

type t =
  { config : config
  ; mutable buy_volume : float
  ; mutable sell_volume : float
  ; buckets : float array        (* ring buffer of imbalances *)
  ; mutable bucket_idx : int
  ; mutable bucket_count : int
  ; mutable last_price : int
  ; classification : classification
  }

(** Reject a configuration that cannot produce progress.

    [bucket_volume <= 0] leaves no space for volume to fill, so the split loop
    in [update] could not advance; [n_buckets <= 0] makes the ring buffer's
    [mod] raise on the first push. Both are construction-time programming
    errors, so they are refused HERE — once, off the trading path — rather than
    on a tick. *)
let validate_config (c : config) =
  if c.bucket_volume <= 0 then
    invalid_arg "Vpin.create: bucket_volume must be positive";
  if c.n_buckets <= 0 then
    invalid_arg "Vpin.create: n_buckets must be positive"

let create ?(config = default_config) ?(classification = `Tick) () =
  validate_config config;
  let cls = match classification with
    | `Tick -> Tick
    | `Bvc vol_window -> Bvc_mode (Bvc.create ~vol_window)
  in
  { config
  ; buy_volume = 0.0
  ; sell_volume = 0.0
  ; buckets = Array.create ~len:config.n_buckets 0.0
  ; bucket_idx = 0
  ; bucket_count = 0
  ; last_price = 0
  ; classification = cls
  }

(** Push a completed bucket's imbalance into the ring buffer. *)
let push_bucket t =
  let total = t.buy_volume +. t.sell_volume in
  if Float.(total > 0.0) then (
    let imbalance = Float.abs (t.buy_volume -. t.sell_volume) /. total in
    t.buckets.(t.bucket_idx) <- imbalance;
    t.bucket_idx <- (t.bucket_idx + 1) mod t.config.n_buckets;
    t.bucket_count <- Int.min (t.bucket_count + 1) t.config.n_buckets);
  t.buy_volume <- 0.0;
  t.sell_volume <- 0.0

let update t ~price_cents ~volume ~(side : side option) =
  (* Every refusal is decided BEFORE anything mutates.
     `Trader.run_strategy_cycle` feeds own fills here, so this runs on the
     trading path — and the two statements below this guard both change state
     that later ticks read: `Bvc.update_vol` stirs the volatility window, and
     `t.last_price <- price_cents` moves the baseline the NEXT tick's price
     change is measured from. An update that mutates and then raises leaves the
     estimator strictly worse than one that ignored the tick: a baseline
     advanced with no volume attributed to it, and a caller that has no way to
     tell which half happened. *)
  let bucket_volume = Float.of_int t.config.bucket_volume in
  if volume <= 0 || Float.(bucket_volume <= 0.0) then ()
  else (
    let price_change = Float.of_int (price_cents - t.last_price) in
    let buy, sell =
      match t.classification with
      | Bvc_mode bvc when t.last_price > 0 ->
        Bvc.update_vol bvc ~price_change;
        Bvc.classify bvc ~price_change ~volume
      | Bvc_mode _ ->
        (* First trade — can't classify, split 50/50 *)
        let half = Float.of_int volume /. 2.0 in
        (half, half)
      | Tick ->
        let vol_f = Float.of_int volume in
        match side with
        | Some Buy -> (vol_f, 0.0)
        | Some Sell -> (0.0, vol_f)
        | None -> (vol_f /. 2.0, vol_f /. 2.0)
    in
    t.last_price <- price_cents;
    (* Preserve equal-volume buckets, including every crossed boundary and
       the unfinished remainder. Classification applies to each piece. *)
    let buy_fraction = buy /. (buy +. sell) in
    let remaining = ref (Float.of_int volume) in
    while Float.(!remaining > 0.0) do
      let space = bucket_volume -. (t.buy_volume +. t.sell_volume) in
      if Float.(space <= 0.0) then
        (* Unreachable as the type is constructed: `create` rejects a
           non-positive `bucket_volume`, `config` is immutable, and
           `push_bucket` zeroes the accumulators — so a full bucket is always
           flushed before this is read again. It is here because of what
           happens if it ever is not, which is NOT a hang and is worse.

           Measured with the guard removed, from accumulators at 250/30 against
           a bucket of 100, feeding a single 50-unit buy: `space` is −180, so
           `chunk` is NEGATIVE, `remaining` GROWS rather than shrinks, and the
           loop spins through the accumulators until they fall back in range —
           pushing THREE buckets and leaving vpin at 0.80. Fifty units of real
           volume manufactured three buckets' worth of toxicity signal. The
           loop does terminate, so nothing raises and nothing hangs; the gate
           simply reads fabricated data.

           Flushing restores `space = bucket_volume > 0`, so the next iteration
           consumes real volume no matter how the accumulators got there. *)
        push_bucket t
      else begin
        let completes_bucket = Float.(!remaining >= space) in
        let chunk = Float.min !remaining space in
        let chunk_buy = chunk *. buy_fraction in
        t.buy_volume <- t.buy_volume +. chunk_buy;
        t.sell_volume <- t.sell_volume +. (chunk -. chunk_buy);
        remaining := !remaining -. chunk;
        if completes_bucket then push_bucket t
      end
    done)

let vpin t =
  if t.bucket_count = 0 then Float.nan
  else
    let sum = ref 0.0 in
    for i = 0 to t.bucket_count - 1 do
      sum := !sum +. t.buckets.(i)
    done;
    !sum /. Float.of_int t.bucket_count

let check t =
  let v = vpin t in
  if Float.is_nan v then
    { approved = true; vpin = v; reason = "insufficient data"; scale = 1.0 }
  else if Float.(v >= t.config.toxicity_threshold) then
    { approved = false; vpin = v
    ; reason = sprintf "VPIN %.3f >= threshold %.3f" v t.config.toxicity_threshold
    ; scale = 0.0 }
  else if Float.(v >= t.config.scale_threshold) then
    let range = t.config.toxicity_threshold -. t.config.scale_threshold in
    let scale =
      if Float.(range <= 0.0) then t.config.min_scale
      else
        let pct = (v -. t.config.scale_threshold) /. range in
        Float.max t.config.min_scale (1.0 -. pct *. (1.0 -. t.config.min_scale))
    in
    { approved = true; vpin = v
    ; reason = sprintf "VPIN %.3f: scaling to %.2f" v scale
    ; scale }
  else
    { approved = true; vpin = v; reason = "ok"; scale = 1.0 }

let reset t =
  t.buy_volume <- 0.0;
  t.sell_volume <- 0.0;
  Array.fill t.buckets ~pos:0 ~len:t.config.n_buckets 0.0;
  t.bucket_idx <- 0;
  t.bucket_count <- 0;
  t.last_price <- 0
