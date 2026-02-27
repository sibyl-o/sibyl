(** Structured JSONL logging for trading events.

    Outputs one JSON object per line, compatible with Sibyl Python's
    LogQueryEngine (DuckDB). Supports level-based filtering.

    Levels: debug < info < warn < error *)

open! Core

(** Log levels — ordered by severity. *)
type level = Debug | Info | Warn | Error_
[@@deriving compare, equal, sexp]

let level_to_string = function
  | Debug -> "debug"
  | Info -> "info"
  | Warn -> "warn"
  | Error_ -> "error"

let level_of_string = function
  | "debug" -> Debug
  | "warn" | "warning" -> Warn
  | "error" -> Error_
  | _ -> Info  (* default *)

let level_to_int = function
  | Debug -> 0
  | Info -> 1
  | Warn -> 2
  | Error_ -> 3

(** Logger state. *)
type t =
  { mutable out : Out_channel.t option
  ; min_level : level
  }

(** Create logger. If path is None, logs to stderr. *)
let create ?(min_level = Info) ?(path : string option) () : t =
  let out =
    match path with
    | Some p -> Some (Out_channel.create ~append:true p)
    | None -> None
  in
  { out; min_level }

(** Close the log file. *)
let close (t : t) =
  match t.out with
  | Some ch -> Out_channel.close ch; t.out <- None
  | None -> ()

(** Should this level be logged? *)
let should_log (t : t) (level : level) : bool =
  level_to_int level >= level_to_int t.min_level

(** Write a JSON line. *)
let write_json (t : t) (json : Yojson.Safe.t) =
  let line = Yojson.Safe.to_string json in
  match t.out with
  | Some ch ->
    Out_channel.output_string ch line;
    Out_channel.output_char ch '\n';
    Out_channel.flush ch
  | None ->
    Core.eprintf "%s\n" line

(** Get current ISO timestamp. *)
let timestamp () =
  let now = Time_float.now () in
  Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc

(** Log a trading signal. *)
let log_signal (t : t) ~(instrument : string) ~(side : string)
    ~(quantity : int) ~(price_cents : int) ~(reason : string) =
  if should_log t Info then
    write_json t
      (`Assoc
         [ "timestamp", `String (timestamp ())
         ; "level", `String "info"
         ; "event", `String "signal"
         ; "instrument", `String instrument
         ; "side", `String side
         ; "quantity", `Int quantity
         ; "price_cents", `Int price_cents
         ; "reason", `String reason
         ])

(** Log a cycle result. *)
let log_cycle (t : t) ~(cycle : int) ~(signals : int) ~(orders : int)
    ~(errors : string list) ~(net_delta : float) =
  let level = if List.is_empty errors then Debug else Info in
  if should_log t level then
    write_json t
      (`Assoc
         [ "timestamp", `String (timestamp ())
         ; "level", `String (level_to_string level)
         ; "event", `String "cycle"
         ; "cycle", `Int cycle
         ; "signals_generated", `Int signals
         ; "orders_placed", `Int orders
         ; "net_delta", `Float net_delta
         ; "errors", `List (List.map errors ~f:(fun e -> `String e))
         ])

(** Log a risk violation. *)
let log_risk_violation (t : t) ~(reason : string) ~(signal_reason : string) =
  if should_log t Warn then
    write_json t
      (`Assoc
         [ "timestamp", `String (timestamp ())
         ; "level", `String "warn"
         ; "event", `String "risk_violation"
         ; "reason", `String reason
         ; "signal", `String signal_reason
         ])

(** Log a checkpoint save. *)
let log_checkpoint (t : t) ~(path : string) ~(positions : int) ~(cycle : int) =
  if should_log t Info then
    write_json t
      (`Assoc
         [ "timestamp", `String (timestamp ())
         ; "level", `String "info"
         ; "event", `String "checkpoint"
         ; "path", `String path
         ; "positions", `Int positions
         ; "cycle", `Int cycle
         ])

(** Log an error. *)
let log_error (t : t) ~(message : string) =
  if should_log t Error_ then
    write_json t
      (`Assoc
         [ "timestamp", `String (timestamp ())
         ; "level", `String "error"
         ; "event", `String "error"
         ; "message", `String message
         ])

(** Log startup info. *)
let log_startup (t : t) ~(instruments : string list) ~(strategy : string)
    ~(paper_mode : bool) =
  if should_log t Info then
    write_json t
      (`Assoc
         [ "timestamp", `String (timestamp ())
         ; "level", `String "info"
         ; "event", `String "startup"
         ; "strategy", `String strategy
         ; "paper_mode", `Bool paper_mode
         ; "instruments", `List (List.map instruments ~f:(fun i -> `String i))
         ])

(** Log a shutdown summary. *)
let log_shutdown (t : t) ~(reason : string) ~(orders_cancelled : int)
    ~(positions_at_shutdown : int) ~(final_equity_cents : int)
    ~(total_cycles : int) ~(total_orders : int) ~(errors : string list) =
  if should_log t Info then
    write_json t
      (`Assoc
         [ "timestamp", `String (timestamp ())
         ; "level", `String "info"
         ; "event", `String "shutdown"
         ; "reason", `String reason
         ; "orders_cancelled", `Int orders_cancelled
         ; "positions_at_shutdown", `Int positions_at_shutdown
         ; "final_equity_cents", `Int final_equity_cents
         ; "total_cycles", `Int total_cycles
         ; "total_orders", `Int total_orders
         ; "errors", `List (List.map errors ~f:(fun e -> `String e))
         ])

(** Log a generic structured event with caller-provided fields. *)
let log_event (t : t) ~(level : level) ~(event : string)
    ~(fields : (string * Yojson.Safe.t) list) =
  if should_log t level then
    write_json t
      (`Assoc
         ([ "timestamp", `String (timestamp ())
          ; "level", `String (level_to_string level)
          ; "event", `String event
          ] @ fields))
