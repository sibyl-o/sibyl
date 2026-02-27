(** Position checkpoint — JSON persistence for crash recovery.

    Saves portfolio state (positions, balance, counters) to a JSON file
    using atomic write (tmp + rename) for crash safety.

    Compatible with Sibyl's paper checkpoint pattern. *)

open! Core
open Sibyl_contract.Instrument
open Ppx_yojson_conv_lib.Yojson_conv

(** Serializable position for checkpoint. *)
type checkpoint_position =
  { instrument : instrument
  ; quantity : int
  ; avg_price_cents : int
  ; unrealized_pnl_cents : int
  }
[@@deriving yojson]

(** Identity yojson converters for raw JSON blobs. *)
let yojson_of_json_blob (j : Yojson.Safe.t) : Yojson.Safe.t = j
let json_blob_of_yojson (j : Yojson.Safe.t) : Yojson.Safe.t = j

type json_blob = Yojson.Safe.t
let yojson_of_json_blob = yojson_of_json_blob
let json_blob_of_yojson = json_blob_of_yojson

(** Full checkpoint state. *)
type t =
  { positions : checkpoint_position list
  ; available_cents : int
  ; total_equity_cents : int
  ; cycle_count : int
  ; total_orders : int
  ; saved_at : string  (** ISO 8601 timestamp *)
  ; kill_switch_state : json_blob option [@yojson.option]
  ; slippage_state : json_blob option [@yojson.option]
  ; order_tracker_state : json_blob option [@yojson.option]
  ; pnl_tracker_state : json_blob option [@yojson.option]
  ; greeks_snapshot : json_blob option [@yojson.option]
  }
[@@deriving yojson]

(** Save checkpoint to file using atomic write. *)
let save (ckpt : t) ~(path : string) : (unit, string) Result.t =
  try
    let json = yojson_of_t ckpt in
    let content = Yojson.Safe.pretty_to_string json ^ "\n" in
    let tmp_path = path ^ ".tmp" in
    Out_channel.write_all tmp_path ~data:content;
    Core_unix.rename ~src:tmp_path ~dst:path;
    Ok ()
  with
  | exn -> Error (sprintf "checkpoint save failed: %s" (Exn.to_string exn))

(** Load checkpoint from file. Returns None if file doesn't exist. *)
let load ~(path : string) : (t option, string) Result.t =
  if not (Sys_unix.file_exists_exn path)
  then Ok None
  else
    try
      let content = In_channel.read_all path in
      let json = Yojson.Safe.from_string content in
      let ckpt = t_of_yojson json in
      Ok (Some ckpt)
    with
    | exn -> Error (sprintf "checkpoint load failed: %s" (Exn.to_string exn))

(** Create checkpoint from paper client state. *)
let from_paper_state
  ~(positions : position list)
  ~(balance : balance)
  ~(cycle_count : int)
  ~(total_orders : int)
  ?(kill_switch_state : Yojson.Safe.t option)
  ?(slippage_state : Yojson.Safe.t option)
  ?(order_tracker_state : Yojson.Safe.t option)
  ?(pnl_tracker_state : Yojson.Safe.t option)
  ?(greeks_snapshot : Yojson.Safe.t option)
  ()
  : t
  =
  let positions =
    List.map positions ~f:(fun p ->
      { instrument = p.instrument
      ; quantity = p.quantity
      ; avg_price_cents = p.avg_price_cents
      ; unrealized_pnl_cents = p.unrealized_pnl_cents
      })
  in
  let now = Time_float.now () in
  let saved_at =
    Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc
  in
  { positions
  ; available_cents = balance.available_cents
  ; total_equity_cents = balance.total_equity_cents
  ; cycle_count
  ; total_orders
  ; saved_at
  ; kill_switch_state
  ; slippage_state
  ; order_tracker_state
  ; pnl_tracker_state
  ; greeks_snapshot
  }

(** Restore checkpoint into paper client state. *)
let restore_to_paper
  (conn : Sibyl_exchange.Paper.connection)
  (ckpt : t)
  : unit
  =
  (* Restore balance *)
  conn.balance <-
    { conn.balance with
      available_cents = ckpt.available_cents
    ; total_equity_cents = ckpt.total_equity_cents
    };
  (* Restore positions *)
  Hashtbl.clear conn.positions;
  List.iter ckpt.positions ~f:(fun cp ->
    let key = instrument_to_string cp.instrument in
    let pos : position =
      { instrument = cp.instrument
      ; quantity = cp.quantity
      ; avg_price_cents = cp.avg_price_cents
      ; unrealized_pnl_cents = cp.unrealized_pnl_cents
      }
    in
    Hashtbl.set conn.positions ~key ~data:pos)
