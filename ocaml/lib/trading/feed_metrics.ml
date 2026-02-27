(** Live feed metrics — tracks latency, fill rate, and message throughput.

    Rolling-window metrics for the execution pipeline:
    - Order/fill counters with fill rate
    - Latency percentiles (p50, p95, p99) over a ring buffer
    - Message throughput (messages per second)

    All operations are O(1) amortized; percentile computation
    sorts a copy of the latency window (O(w log w) where w = window). *)

open! Core

type config =
  { window : int            (** Rolling window size for latencies, default 100 *)
  ; report_interval : int   (** Report every N cycles, default 50 *)
  }
[@@deriving sexp]

let default_config = { window = 100; report_interval = 50 }

type t =
  { config : config
  ; latencies : float Queue.t       (** Order-to-fill latency in ms, ring buffer *)
  ; mutable orders : int
  ; mutable fills : int
  ; mutable messages : int
  ; mutable first_message_at : Time_ns.t option
  ; mutable last_message_at : Time_ns.t option
  }

(** Create a new feed metrics tracker. *)
let create ?(config = default_config) () =
  { config
  ; latencies = Queue.create ()
  ; orders = 0
  ; fills = 0
  ; messages = 0
  ; first_message_at = None
  ; last_message_at = None
  }

(** Record an order submission for [instrument]. *)
let record_order t ~instrument:(_ : string) =
  t.orders <- t.orders + 1

(** Record a fill for [instrument] with observed [latency_ms].
    Enqueues into the latency ring buffer, evicting the oldest entry
    when the window capacity is reached. *)
let record_fill t ~instrument:(_ : string) ~latency_ms =
  t.fills <- t.fills + 1;
  Queue.enqueue t.latencies latency_ms;
  while Queue.length t.latencies > t.config.window do
    ignore (Queue.dequeue_exn t.latencies : float)
  done

(** Record a message arrival and update timestamps. *)
let record_message t =
  let now = Time_ns.now () in
  t.messages <- t.messages + 1;
  (match t.first_message_at with
   | None -> t.first_message_at <- Some now
   | Some _ -> ());
  t.last_message_at <- Some now

(** Fill rate = fills / orders. Returns 0.0 if no orders recorded. *)
let fill_rate t =
  if t.orders = 0 then 0.0
  else Float.of_int t.fills /. Float.of_int t.orders

(** Compute a percentile from the latency queue.
    Sorts a copy of the queue, picks index min(n-1, round(n * pct)).
    Returns None if queue is empty. *)
let percentile t pct =
  let n = Queue.length t.latencies in
  if n = 0 then None
  else begin
    let arr = Queue.to_array t.latencies in
    Array.sort arr ~compare:Float.compare;
    let idx = Float.to_int (Float.round_nearest (Float.of_int n *. pct)) in
    let idx = min (n - 1) idx in
    Some arr.(idx)
  end

(** 50th percentile (median) of recorded latencies. *)
let latency_p50 t = percentile t 0.50

(** 95th percentile of recorded latencies. *)
let latency_p95 t = percentile t 0.95

(** 99th percentile of recorded latencies. *)
let latency_p99 t = percentile t 0.99

(** Messages per second since first message. Returns 0.0 if fewer than 2 messages. *)
let messages_per_second t =
  match t.first_message_at, t.last_message_at with
  | Some first, Some last ->
    let elapsed = Time_ns.diff last first in
    let secs = Time_ns.Span.to_sec elapsed in
    if Float.(secs <= 0.0) then Float.of_int t.messages
    else Float.of_int t.messages /. secs
  | _ -> 0.0

(** Produce a JSON snapshot of all metrics. *)
let snapshot t : Yojson.Safe.t =
  let opt_float = function
    | Some v -> `Float v
    | None -> `Null
  in
  `Assoc
    [ ("orders", `Int t.orders)
    ; ("fills", `Int t.fills)
    ; ("fill_rate", `Float (fill_rate t))
    ; ("latency_p50", opt_float (latency_p50 t))
    ; ("latency_p95", opt_float (latency_p95 t))
    ; ("latency_p99", opt_float (latency_p99 t))
    ; ("messages", `Int t.messages)
    ; ("msg_per_sec", `Float (messages_per_second t))
    ]
