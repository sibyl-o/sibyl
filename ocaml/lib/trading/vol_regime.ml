(** Rolling realized vol → percentile ranking → vol_level classification.

    Maintains two circular buffers:
    - A short window of mid-prices (default 30) for computing log-return vol
    - A long window of realized vol snapshots (default 720 ≈ 24h at 2-min bars)
      for percentile ranking

    Classification:
    - <25th percentile  → Low_vol
    - 25th–75th         → Normal_vol
    - >75th percentile  → High_vol
    - Insufficient data → Normal_vol *)

open! Core

(* ── Circular buffer (array-backed ring) ─────────────────────── *)

module Ring : sig
  type t

  val create : int -> t
  val push : t -> float -> unit
  val length : t -> int
  val capacity : t -> int
  val to_array : t -> float array   (** filled portion only *)
end = struct
  type t =
    { buf : float array
    ; cap : int
    ; mutable write_pos : int
    ; mutable count : int
    }

  let create cap =
    if cap <= 0 then invalid_arg "Ring.create: capacity must be > 0";
    { buf = Array.create ~len:cap 0.0; cap; write_pos = 0; count = 0 }

  let push t v =
    t.buf.(t.write_pos) <- v;
    t.write_pos <- (t.write_pos + 1) mod t.cap;
    if t.count < t.cap then t.count <- t.count + 1

  let length t = t.count
  let capacity t = t.cap

  let to_array t =
    if t.count < t.cap then
      (* buffer not yet full — elements are [0 .. count-1] *)
      Array.sub t.buf ~pos:0 ~len:t.count
    else begin
      (* buffer full — oldest is at write_pos, wraps around *)
      let a = Array.create ~len:t.cap 0.0 in
      let start = t.write_pos in
      Array.blit ~src:t.buf ~dst:a ~src_pos:start ~dst_pos:0
        ~len:(t.cap - start);
      Array.blit ~src:t.buf ~dst:a ~src_pos:0 ~dst_pos:(t.cap - start)
        ~len:start;
      a
    end
end

(* ── Main type ───────────────────────────────────────────────── *)

type t =
  { short_window : int                (** price history size for vol calc *)
  ; prices : Ring.t                   (** mid-price ring buffer *)
  ; vol_history : Ring.t              (** realized vol snapshots *)
  ; mutable obs_count : int           (** total price observations received *)
  }

(** Bars per year at 2-minute intervals: 365.25 × 24 × 30 = 262,800. *)
let bars_per_year = 262_800.0

(** Create a new vol regime classifier.

    @param short_window  number of mid-prices for realized vol (default 30)
    @param long_window   number of vol snapshots for percentile (default 720) *)
let create ?(short_window = 30) ?(long_window = 720) () =
  { short_window
  ; prices = Ring.create short_window
  ; vol_history = Ring.create long_window
  ; obs_count = 0
  }

(** Compute annualized realized vol from log returns in the price buffer.
    Returns 0.0 when fewer than 2 prices are available. *)
let realized_vol t =
  let n = Ring.length t.prices in
  if n < 2 then 0.0
  else begin
    let prices = Ring.to_array t.prices in
    let num_returns = n - 1 in
    (* compute log returns *)
    let returns = Array.create ~len:num_returns 0.0 in
    for i = 0 to num_returns - 1 do
      returns.(i) <- Float.log (prices.(i + 1) /. prices.(i))
    done;
    (* sample mean *)
    let sum = Array.fold returns ~init:0.0 ~f:( +. ) in
    let mean = sum /. Float.of_int num_returns in
    (* sample variance (Bessel correction) *)
    let sum_sq =
      Array.fold returns ~init:0.0 ~f:(fun acc r ->
        let d = r -. mean in
        acc +. (d *. d))
    in
    if num_returns < 2 then
      (* only 1 return → use |return| as vol proxy (no variance possible) *)
      Float.abs returns.(0) *. Float.sqrt bars_per_year
    else begin
      let var = sum_sq /. Float.of_int (num_returns - 1) in
      Float.sqrt (var *. bars_per_year)
    end
  end

(** Feed a new mid-price observation.
    Non-positive prices are silently ignored. *)
let update t ~mid_price =
  if Float.(mid_price > 0.0) then begin
    Ring.push t.prices mid_price;
    t.obs_count <- t.obs_count + 1;
    (* Once we have enough prices, snapshot the realized vol *)
    if Ring.length t.prices >= 2 then begin
      let rv = realized_vol t in
      Ring.push t.vol_history rv
    end
  end

(** Percentile of current realized vol within the history buffer.
    Returns 0.5 when history is empty or all values are identical. *)
let current_percentile t =
  let n = Ring.length t.vol_history in
  if n < 2 then 0.5   (* not enough history → middle *)
  else begin
    let current_rv = realized_vol t in
    let hist = Ring.to_array t.vol_history in
    (* Guard: if all vol snapshots are identical (std_dev = 0),
       percentile is undefined — return 0.5 (Normal_vol). *)
    let min_v = Array.fold hist ~init:Float.infinity ~f:Float.min in
    let max_v = Array.fold hist ~init:Float.neg_infinity ~f:Float.max in
    if Float.(max_v -. min_v < 1e-15) then 0.5
    else begin
      let below =
        Array.count hist ~f:(fun v -> Float.(v < current_rv))
      in
      Float.of_int below /. Float.of_int n
    end
  end

(** Classify the current volatility regime. *)
let classify t =
  if Ring.length t.prices < t.short_window then
    Regime.Normal_vol   (* insufficient data → default *)
  else begin
    let pct = current_percentile t in
    if Float.(pct < 0.25) then Regime.Low_vol
    else if Float.(pct > 0.75) then Regime.High_vol
    else Regime.Normal_vol
  end

(** Number of price observations received so far. *)
let observation_count t = t.obs_count
