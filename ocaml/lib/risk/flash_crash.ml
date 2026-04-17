(** Flash crash detector — composite microstructure signal.

    Three independent signals:
    1. CUSUM structural break — Page's two-sided detector on price changes
    2. VPIN toxicity — reads external VPIN value
    3. Spread blow-out — bid-ask spread vs rolling median baseline

    Trigger logic:
    - 0 signals → Ok
    - 1 signal  → Warning (log only)
    - 2+ signals → Critical → sets cooldown period

    Mirrors Sibyl's FlashCrashDetector in src/sibyl/monitoring/flash_crash.py. *)

open! Core

type config =
  { cusum_threshold : float      (** default 8.0 *)
  ; cusum_drift : float          (** default 0.5 *)
  ; vpin_threshold : float       (** default 0.8 *)
  ; spread_multiplier : float    (** default 3.0 *)
  ; cooldown_s : float           (** default 600.0 *)
  ; spread_baseline_window : int (** default 50 *)
  }
[@@deriving sexp]

let default_config =
  (* CUSUM operates on log returns (dimensionless). Typical daily log return
     ~0.01, flash-crash log return at -0.05 to -0.10. Threshold 0.5 = ~50%
     cumulative deviation from mean — triggers on sustained multi-% moves. *)
  { cusum_threshold = 0.5
  ; cusum_drift = 0.005
  ; vpin_threshold = 0.8
  ; spread_multiplier = 3.0
  ; cooldown_s = 600.0
  ; spread_baseline_window = 50
  }

type level = Ok | Warning | Critical

type status =
  { level : level
  ; active_signals : string list
  ; in_cooldown : bool
  }

(** CUSUM — Page's two-sided structural break detector.

    Tracks positive and negative accumulators against an incrementally
    updated online mean.  Triggers when either accumulator exceeds the
    configured threshold, then resets both to zero. *)
module Cusum = struct
  type t =
    { mutable s_pos : float
    ; mutable s_neg : float
    ; mutable mean : float
    ; mutable count : int
    ; threshold : float
    ; drift : float
    }

  let create ~threshold ~drift =
    { s_pos = 0.0
    ; s_neg = 0.0
    ; mean = 0.0
    ; count = 0
    ; threshold
    ; drift
    }

  let update t ~value =
    (* Incremental mean *)
    t.count <- t.count + 1;
    t.mean <- t.mean +. (value -. t.mean) /. Float.of_int t.count;
    let x = value -. t.mean in
    t.s_pos <- Float.max 0.0 (t.s_pos +. x -. t.drift);
    t.s_neg <- Float.max 0.0 (t.s_neg -. x -. t.drift);
    let triggered =
      Float.(t.s_pos > t.threshold) || Float.(t.s_neg > t.threshold)
    in
    if triggered then begin
      t.s_pos <- 0.0;
      t.s_neg <- 0.0;
      (* Reset mean after structural break — the old regime's mean is
         no longer representative of the new price level. *)
      t.mean <- 0.0;
      t.count <- 0
    end;
    triggered

  let reset t =
    t.s_pos <- 0.0;
    t.s_neg <- 0.0;
    t.mean <- 0.0;
    t.count <- 0
end

(** Spread baseline — circular buffer for rolling median. *)
module Spread_baseline = struct
  type t =
    { buffer : float array
    ; mutable write_idx : int
    ; mutable count : int
    ; window : int
    }

  let create ~window =
    { buffer = Array.create ~len:window 0.0
    ; write_idx = 0
    ; count = 0
    ; window
    }

  (** Return the median of the current observations (or nan if empty). *)
  let median t =
    if t.count = 0 then Float.nan
    else begin
      let n = t.count in
      let vals = Array.sub t.buffer ~pos:0 ~len:n in
      Array.sort vals ~compare:Float.compare;
      if n % 2 = 1 then vals.(n / 2)
      else (vals.(n / 2 - 1) +. vals.(n / 2)) /. 2.0
    end

  (** Push a new observation into the buffer. *)
  let push t ~value =
    t.buffer.(t.write_idx) <- value;
    t.write_idx <- (t.write_idx + 1) mod t.window;
    t.count <- Int.min (t.count + 1) t.window

  let reset t =
    Array.fill t.buffer ~pos:0 ~len:t.window 0.0;
    t.write_idx <- 0;
    t.count <- 0
end

type t =
  { config : config
  ; cusum : Cusum.t
  ; spread_baseline : Spread_baseline.t
  ; mutable cooldown_until : Time_float.t
  ; mutable last_status : status
  ; mutable last_price : float
  }

let create config =
  { config
  ; cusum = Cusum.create ~threshold:config.cusum_threshold ~drift:config.cusum_drift
  ; spread_baseline = Spread_baseline.create ~window:config.spread_baseline_window
  ; cooldown_until = Time_float.epoch
  ; last_status = { level = Ok; active_signals = []; in_cooldown = false }
  ; last_price = Float.nan
  }

let in_cooldown t =
  let now = Time_float.now () in
  Time_float.( < ) now t.cooldown_until

let update t ~price ~spread_bps ~vpin =
  let now = Time_float.now () in
  (* During cooldown, always return Critical *)
  if Time_float.( < ) now t.cooldown_until then begin
    let s =
      { level = Critical
      ; active_signals = [ "cooldown" ]
      ; in_cooldown = true
      }
    in
    t.last_status <- s;
    s
  end
  else begin
    let signals = ref [] in
    (* 1. CUSUM on LOG returns (not raw $ deltas).
       Raw deltas are dollar-scale-dependent: $100 move on BTC at $50k (0.2%)
       looks identical to $100 on SPY at $500 (20%). Log returns normalize
       across instruments so CUSUM thresholds translate. *)
    if not (Float.is_nan t.last_price) && Float.(t.last_price > 0.0)
       && Float.(price > 0.0) then begin
      let log_return = Float.log (price /. t.last_price) in
      if Cusum.update t.cusum ~value:log_return then
        signals := "cusum" :: !signals
    end;
    t.last_price <- price;
    (* 2. VPIN toxicity *)
    if Float.(vpin > t.config.vpin_threshold) then
      signals := "vpin" :: !signals;
    (* 3. Spread blow-out: check BEFORE updating baseline *)
    let baseline = Spread_baseline.median t.spread_baseline in
    if (not (Float.is_nan baseline))
       && Float.(baseline > 0.0)
       && Float.(spread_bps > baseline *. t.config.spread_multiplier)
    then
      signals := "spread" :: !signals;
    (* Update baseline AFTER checking *)
    Spread_baseline.push t.spread_baseline ~value:spread_bps;
    (* Determine level *)
    let active_signals = List.rev !signals in
    let n = List.length active_signals in
    let level =
      if n >= 2 then Critical
      else if n = 1 then Warning
      else Ok
    in
    (* If Critical, set cooldown *)
    if match level with Critical -> true | _ -> false then
      t.cooldown_until <- Time_float.add now (Time_float.Span.of_sec t.config.cooldown_s);
    let s = { level; active_signals; in_cooldown = false } in
    t.last_status <- s;
    s
  end

let reset t =
  Cusum.reset t.cusum;
  Spread_baseline.reset t.spread_baseline;
  t.cooldown_until <- Time_float.epoch;
  t.last_price <- Float.nan;
  t.last_status <- { level = Ok; active_signals = []; in_cooldown = false }

let status t = t.last_status
