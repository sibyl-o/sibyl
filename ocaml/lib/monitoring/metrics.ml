(** Engine-wide performance metrics collector.

    Ring-buffer histograms for cycle timing / signal counts, atomic counters
    for fills/cancels/errors/risk blocks, and a JSON snapshot for IPC export.

    Window-based: only the last [capacity] observations are kept for percentile
    calculations. Counters are cumulative (session lifetime). *)

open! Core

(* ── Ring-buffer histogram ─────────────────────── *)

type histogram =
  { window : float Queue.t
  ; capacity : int
  }

let create_histogram ?(capacity = 200) () =
  { window = Queue.create (); capacity }

let record_value h v =
  if Queue.length h.window >= h.capacity then
    ignore (Queue.dequeue_exn h.window : float);
  Queue.enqueue h.window v

let histogram_count h = Queue.length h.window

let histogram_mean h =
  let n = Queue.length h.window in
  if n = 0 then 0.0
  else
    let sum = Queue.fold h.window ~init:0.0 ~f:(fun acc x -> acc +. x) in
    sum /. Float.of_int n

let percentile h p =
  let n = Queue.length h.window in
  if n = 0 then 0.0
  else
    let arr = Queue.to_array h.window in
    Array.sort arr ~compare:Float.compare;
    let idx = Float.to_int (Float.round_down (p *. Float.of_int (n - 1))) in
    let idx = Int.max 0 (Int.min idx (n - 1)) in
    arr.(idx)

(* ── Counter ───────────────────────────────────── *)

type counter = { mutable value : int }

let create_counter () = { value = 0 }
let incr c = c.value <- c.value + 1

(* ── Metrics collector ─────────────────────────── *)

type t =
  { cycle_time_ms : histogram
  ; signals_per_cycle : histogram
  ; risk_blocks : (string, counter) Hashtbl.t
  ; fill_count : counter
  ; partial_fill_count : counter
  ; cancel_count : counter
  ; error_count : counter
  ; total_cycles : counter
  ; session_start : Time_ns.t
  }

let create ?(window = 200) () =
  { cycle_time_ms = create_histogram ~capacity:window ()
  ; signals_per_cycle = create_histogram ~capacity:window ()
  ; risk_blocks = Hashtbl.create (module String)
  ; fill_count = create_counter ()
  ; partial_fill_count = create_counter ()
  ; cancel_count = create_counter ()
  ; error_count = create_counter ()
  ; total_cycles = create_counter ()
  ; session_start = Time_ns.now ()
  }

(* ── Recording ─────────────────────────────────── *)

let record_cycle t ~duration_ms ~signals =
  incr t.total_cycles;
  record_value t.cycle_time_ms duration_ms;
  record_value t.signals_per_cycle (Float.of_int signals)

let record_risk_block t ~layer =
  let c = Hashtbl.find_or_add t.risk_blocks layer ~default:create_counter in
  incr c

let record_fill t ~partial =
  incr t.fill_count;
  if partial then incr t.partial_fill_count

let record_cancel t = incr t.cancel_count
let record_error t = incr t.error_count

(* ── Snapshot (JSON) ───────────────────────────── *)

let snapshot t : Yojson.Safe.t =
  let uptime_s =
    Time_ns.Span.to_sec (Time_ns.diff (Time_ns.now ()) t.session_start) in
  let risk_json =
    Hashtbl.fold t.risk_blocks ~init:[] ~f:(fun ~key ~data acc ->
      (key, `Int data.value) :: acc)
  in
  `Assoc
    [ ( "cycle_time_ms"
      , `Assoc
          [ "p50", `Float (percentile t.cycle_time_ms 0.50)
          ; "p95", `Float (percentile t.cycle_time_ms 0.95)
          ; "p99", `Float (percentile t.cycle_time_ms 0.99)
          ; "count", `Int (histogram_count t.cycle_time_ms)
          ] )
    ; ( "signals_per_cycle"
      , `Assoc
          [ "p50", `Float (percentile t.signals_per_cycle 0.50)
          ; "p95", `Float (percentile t.signals_per_cycle 0.95)
          ; "mean", `Float (histogram_mean t.signals_per_cycle)
          ] )
    ; "risk_blocks", `Assoc risk_json
    ; ( "fills"
      , `Assoc
          [ "total", `Int t.fill_count.value
          ; "partial", `Int t.partial_fill_count.value
          ] )
    ; "cancels", `Int t.cancel_count.value
    ; "errors", `Int t.error_count.value
    ; "total_cycles", `Int t.total_cycles.value
    ; "uptime_s", `Float uptime_s
    ]
