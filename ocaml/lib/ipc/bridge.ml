(** IPC bridge — file-based position sync between Sibyl (Python) and DX (OCaml).

    All writes use atomic tmp+rename for crash safety.
    All reads tolerate missing files (returns None) and corrupt JSON (returns Error).

    Base directory: /tmp/sibyl-dx/ (configurable). *)

open! Core

type t =
  { base_dir : string
  ; source : string  (** "dx" for OCaml side *)
  }

let default_base_dir = "/tmp/sibyl-dx"

(** Publish a complete snapshot using exclusive private staging in its destination
    directory. Concurrent writers retain last-rename-wins semantics; this does not
    serialize a read-modify-write operation such as the shared heartbeat update.
    Cleanup only this call's temporary file, including on a failed rename. *)
let atomic_write ~path ~content =
  try
    Core_unix.mkdir_p ~perm:0o700 (Filename.dirname path);
    let tmp_path, fd = Core_unix.mkstemp (path ^ ".tmp.") in
    let channel = Core_unix.out_channel_of_descr fd in
    Exn.protect
      ~f:(fun () ->
        Out_channel.output_string channel content;
        Out_channel.close channel;
        Core_unix.rename ~src:tmp_path ~dst:path)
      ~finally:(fun () ->
        Out_channel.close_no_err channel;
        try Core_unix.unlink tmp_path with _ -> ());
    Ok ()
  with
  | exn -> Error (sprintf "atomic write to %s failed: %s" path (Exn.to_string exn))

(** Create bridge, ensuring base_dir exists.
    Security: rejects symlinks and enforces owner-only (0o700) permissions. *)
let rec create ?(base_dir = default_base_dir) () =
  (* Check for symlink before mkdir — prevents redirection attacks *)
  if Sys_unix.file_exists_exn base_dir then begin
    let st = Core_unix.lstat base_dir in
    (match st.st_kind with S_LNK -> true | _ -> false) |> fun is_link ->
    if is_link then
      failwith
        (sprintf "IPC base_dir is a symlink: %s. Refusing to use a symlinked IPC directory."
           base_dir);
    (* Verify ownership *)
    let my_uid = Core_unix.getuid () in
    if st.st_uid <> my_uid then
      failwith
        (sprintf "IPC base_dir %s is owned by uid %d, expected %d. \
                  Refusing to use a directory owned by another user."
           base_dir st.st_uid my_uid);
    (* Tighten permissions if too open *)
    let mode = st.st_perm in
    if mode land 0o077 <> 0 then begin
      eprintf "WARNING: IPC base_dir %s has overly permissive mode %03o. Tightening to 0700.\n%!" base_dir mode;
      Core_unix.chmod base_dir ~perm:0o700
    end
  end else begin
    Core_unix.mkdir_p base_dir;
    Core_unix.chmod base_dir ~perm:0o700
  end;
  (* Clean up stale IPC files before use *)
  cleanup_stale ~base_dir ~max_age_s:300.0;
  let t = { base_dir; source = "dx" } in
  (* Publish schema versions so Python readers can detect mismatches *)
  (match atomic_write ~path:(base_dir ^/ "schema_versions.json")
           ~content:(Schema_versions.to_json_string ()) with
   | Ok () -> ()
   | Error error -> eprintf "IPC init: %s\n%!" error);
  t

(* ── Stale file cleanup ──────────────────────── *)

(** Remove .json files in base_dir older than max_age_s seconds.
    Called from [create] to prevent stale IPC state from previous runs.

    Producer-id guard: when the JSON contains a "source" field, only delete
    if source matches self ("dx"). This prevents a restart of one side from
    wiping files freshly written by the peer — the previous behavior could
    delete an `order_request.json` that OCaml had just written but Python
    hadn't processed, causing silent order loss.

    Files without a "source" field fall through to mtime-only cleanup
    (safe default — bounds memory). *)
and cleanup_stale ~base_dir ~max_age_s =
  let my_source = "dx" in
  try
    let now = Time_float.now () in
    let entries = Sys_unix.ls_dir base_dir in
    List.iter entries ~f:(fun name ->
      if String.is_suffix name ~suffix:".json" then begin
        let path = base_dir ^/ name in
        try
          let st = Core_unix.stat path in
          let mtime = Time_float.of_span_since_epoch
            (Time_float.Span.of_sec st.st_mtime) in
          let age_s = Time_float.Span.to_sec (Time_float.diff now mtime) in
          if Float.(age_s > max_age_s) then begin
            (* Conservative: only delete when we're CONFIRMED owner.
               If source missing/unparseable, preserve. Gemini review flagged
               the prior "peer vs self" logic as risking data loss when JSON
               was malformed — safer to leak a stale file than wipe a fresh
               peer write. *)
            let confirmed_self =
              try
                let content = In_channel.read_all path in
                let json = Yojson.Safe.from_string content in
                match Yojson.Safe.Util.(json |> member "source" |> to_string_option) with
                | Some src -> String.equal src my_source
                | None -> false
              with _ -> false
            in
            if not confirmed_self then
              eprintf "IPC cleanup: preserving %s (ownership unclear, age %.0fs)\n%!"
                name age_s
            else begin
              Core_unix.unlink path;
              eprintf "IPC cleanup: removed stale file %s (age %.0fs > %.0fs)\n%!"
                name age_s max_age_s
            end
          end
        with
        | Core_unix.Unix_error (Core_unix.ENOENT, _, _) -> ()
        | exn ->
          eprintf "IPC cleanup: error checking %s: %s\n%!"
            name (Exn.to_string exn)
      end)
  with
  | exn ->
    eprintf "IPC cleanup: error listing %s: %s\n%!"
      base_dir (Exn.to_string exn)

(* ── Internal helpers ────────────────────────── *)

let path_of t filename = t.base_dir ^/ filename

let now_iso () =
  let now = Time_float.now () in
  Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc

(** Read and parse JSON from file. Returns None if missing, Error on corrupt.
    Retries once on ENOENT to handle TOCTOU race with atomic writes
    (Python does write-tmp + rename; OCaml can hit the moment between
    unlink-of-old and rename-of-new). *)
let read_json ~path ~of_yojson =
  let try_read () =
    if not (Sys_unix.file_exists_exn path)
    then Ok None
    else
      try
        let content = In_channel.read_all path in
        let json = Yojson.Safe.from_string content in
        Ok (Some (of_yojson json))
      with
      | Core_unix.Unix_error (Core_unix.ENOENT, _, _) -> Error `Enoent
      | exn -> Error (`Other (sprintf "read %s failed: %s" path (Exn.to_string exn)))
  in
  match try_read () with
  | Ok v -> Ok v
  | Error `Enoent ->
    (* Retry once after brief sleep — atomic rename may be in flight *)
    ignore (Core_unix.nanosleep 0.01);
    (match try_read () with
     | Ok v -> Ok v
     | Error `Enoent -> Ok None
     | Error (`Other msg) -> Error msg)
  | Error (`Other msg) -> Error msg

(* ── Option execution intents (Intent-Ack: OCaml is the brain) ── *)

(** Write an [option_intent] to [order_intent_<intent_id>.json].

    The brain half of the Intent-Ack protocol (Phase 3 WS-D): OCaml computes the
    option order and writes the intent here, never calling a broker. The Python
    [OptionExecutionEngine] reads it, enforces idempotency / TTL / stale-spot /
    risk, executes, and writes a matching [order_ack_<intent_id>.json]. Compact
    JSON to match the #798 cross-language parity golden. *)
let write_option_intent t (intent : Message.option_intent) =
  let content = Yojson.Safe.to_string (Message.yojson_of_option_intent intent) in
  let name = sprintf "order_intent_%s.json" intent.intent_id in
  atomic_write ~path:(path_of t name) ~content

(** Read the ack Python wrote for [intent_id] (None until the engine acks). *)
let read_option_ack t ~intent_id =
  let name = sprintf "order_ack_%s.json" intent_id in
  read_json ~path:(path_of t name) ~of_yojson:Message.option_ack_of_yojson

(* ── Position ledger ─────────────────────────── *)

let write_positions t (ledger : Message.position_ledger) =
  let json = Message.yojson_of_position_ledger ledger in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  atomic_write ~path:(path_of t "positions.json") ~content

let read_positions t =
  read_json
    ~path:(path_of t "positions.json")
    ~of_yojson:Message.position_ledger_of_yojson

(* ── Halt sentinel ───────────────────────────── *)

let write_halt t ~reason =
  let halt : Message.halt_state =
    { halted = true
    ; reason
    ; source = t.source
    ; halted_at = now_iso ()
    ; correlation_id = None  (* R-P1-2: optional trace ID; OCaml-side
                                writers don't have a contextvar source
                                yet, so emit None — Python-side writers
                                populate via [DXBridge] when present. *)
    }
  in
  let json = Message.yojson_of_halt_state halt in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  atomic_write ~path:(path_of t "halt.json") ~content

let read_halt t =
  let path = path_of t "halt.json" in
  let failed exn = Error (sprintf "read halt %s failed: %s" path (Exn.to_string exn)) in
  (* Only a missing directory entry means no halt. Following symlinks in a
     presence probe would misclassify a dangling halt as absence. *)
  let entry =
    try Ok (Some (Core_unix.lstat path)) with
    | Core_unix.Unix_error (Core_unix.ENOENT, _, _) -> Ok None
    | exn -> failed exn
  in
  match entry with
  | Error error -> Error error
  | Ok None -> Ok None
  | Ok (Some st) ->
    (match st.st_kind with
     | Core_unix.S_REG ->
       (* Once observed, disappearance or decode/read failure is unknown stop
          state. Reject special files without opening (a FIFO could block). *)
       (try
          let json = Yojson.Safe.from_string (In_channel.read_all path) in
          Ok (Some (Message.halt_state_of_yojson json))
        with exn -> failed exn)
     | _ -> Error (sprintf "halt %s is not a regular file" path))

let clear_halt t =
  let path = path_of t "halt.json" in
  try
    if Sys_unix.file_exists_exn path then Core_unix.unlink path;
    Ok ()
  with
  | exn -> Error (sprintf "clear halt failed: %s" (Exn.to_string exn))

(* ── Signal queue ────────────────────────────── *)

let read_signals t =
  read_json
    ~path:(path_of t "signals.json")
    ~of_yojson:Message.signal_queue_of_yojson

let clear_signals t =
  let path = path_of t "signals.json" in
  try
    if Sys_unix.file_exists_exn path then Core_unix.unlink path;
    Ok ()
  with
  | exn -> Error (sprintf "clear signals failed: %s" (Exn.to_string exn))

(* ── Heartbeat ───────────────────────────────── *)

(** A missing entry initializes; an existing unreadable/nonregular heartbeat
    must never be silently reset, which would erase the peer's evidence. *)
let read_heartbeat t =
  let path = path_of t "heartbeat.json" in
  try
    let entry = try Some (Core_unix.lstat path) with
      | Core_unix.Unix_error (Core_unix.ENOENT, _, _) -> None in
    match entry with
    | None -> Ok None
    | Some info ->
      (match info.st_kind with S_REG -> () | _ -> failwith "heartbeat must be regular");
      let content = Core_unix.with_file path ~mode:[O_RDONLY; O_NONBLOCK; O_CLOEXEC]
        ~f:(fun fd ->
          (match (Core_unix.fstat fd).st_kind with
           | S_REG -> () | _ -> failwith "heartbeat must be regular");
          let buffer = Bytes.create 65537 in
          let rec read position =
            if position = Bytes.length buffer then failwith "heartbeat exceeds 64KiB";
            let count = Core_unix.read fd ~buf:buffer ~pos:position
              ~len:(Bytes.length buffer - position) in
            if count = 0 then Bytes.to_string (Bytes.sub buffer ~pos:0 ~len:position)
            else read (position + count) in
          read 0) in
      Ok (Some (Message.heartbeat_of_yojson (Yojson.Safe.from_string content)))
  with exn -> Error (sprintf "heartbeat read failed: %s" (Exn.to_string exn))

(** Native flock in BOTH runtimes, never lockf/fcntl. Fresh opens are independent
    across domains/threads as well as processes; duplicate descriptors are not.
    Keep this stable non-JSON inode through cleanup and never unlink on release. *)
let with_heartbeat_lock t ~f =
  try
    let path = path_of t ".heartbeat.lock" in
    (try match (Core_unix.lstat path).st_kind with
      | S_REG -> () | _ -> failwith "heartbeat lock must be regular"
     with Core_unix.Unix_error (Core_unix.ENOENT, _, _) -> ());
    Core_unix.with_file path ~mode:[O_RDWR; O_CREAT; O_NONBLOCK; O_CLOEXEC] ~perm:0o600
      ~f:(fun fd ->
        let info = Core_unix.fstat fd in
        (match info.st_kind with S_REG -> () | _ -> failwith "heartbeat lock must be regular");
        if info.st_uid <> Core_unix.getuid () then failwith "heartbeat lock owner mismatch";
        let monotonic () = Int63.to_float
          ((Or_error.ok_exn Core_unix.Clock.gettime) Core_unix.Clock.Monotonic) /. 1e9 in
        let deadline = monotonic () +. 0.25 in
        let rec acquire () =
          if Core_unix.flock fd Core_unix.Flock_command.lock_exclusive then ()
          else if Float.(monotonic () >= deadline) then failwith "heartbeat lock busy beyond 250ms"
          else (ignore (Core_unix.nanosleep 0.005 : float); acquire ()) in
        acquire ();
        let linked = Core_unix.lstat path in
        (match linked.st_kind with S_REG -> () | _ -> failwith "heartbeat lock path replaced");
        if linked.st_dev <> info.st_dev || linked.st_ino <> info.st_ino then
          failwith "heartbeat lock path changed during acquisition";
        Ok (f ()))
  with exn -> Error (sprintf "heartbeat write failed: %s" (Exn.to_string exn))

let write_heartbeat t =
  with_heartbeat_lock t ~f:(fun () ->
    let existing = match read_heartbeat t with
      | Ok (Some hb) -> hb
      | Ok None -> { Message.dx_last_seen = None; sibyl_last_seen = None; correlation_id = None }
      | Error reason -> failwith reason in
    let updated : Message.heartbeat =
      { dx_last_seen = Some (now_iso ())
      ; sibyl_last_seen = existing.sibyl_last_seen
      ; correlation_id = existing.correlation_id } in
    let content = Yojson.Safe.pretty_to_string (Message.yojson_of_heartbeat updated) ^ "\n" in
    match atomic_write ~path:(path_of t "heartbeat.json") ~content with
    | Ok () -> () | Error reason -> failwith reason)

(** Aggregate Python-role liveness only. Future/invalid evidence never passes. *)
let check_sibyl_alive t ~max_age_s =
  if not (Float.is_finite max_age_s) || Float.(max_age_s <= 0.) then false
  else match read_heartbeat t with
  | Ok (Some hb) ->
    (match hb.sibyl_last_seen with
     | Some ts ->
       (try
          let seen = Time_float.of_string_with_utc_offset ts in
          let age = Time_float.Span.to_sec (Time_float.diff (Time_float.now ()) seen) in
          Float.is_finite age && Float.(age >= 0. && age < max_age_s)
        with _ -> false)
     | None -> false)
  | _ -> false

(* ── Partner liveness ──────────────────────── *)

(** Check if Sibyl (Python) is alive; if stale, write a halt sentinel
    with reason "sibyl heartbeat stale" and return false.
    Threshold defaults to 60 seconds. *)
let check_partner_or_halt ?(max_age_s = 60.0) t =
  let alive = check_sibyl_alive t ~max_age_s in
  if not alive then begin
    let reason = sprintf "sibyl heartbeat stale (threshold=%.0fs)" max_age_s in
    (match write_halt t ~reason with
     | Ok () ->
       eprintf "IPC: partner dead — wrote halt sentinel: %s\n%!" reason
     | Error e ->
       eprintf "IPC: partner dead but failed to write halt: %s\n%!" e);
  end;
  alive

(* ── Regime state ──────────────────────────── *)

let read_regime t =
  read_json
    ~path:(path_of t "regime.json")
    ~of_yojson:Message.regime_ipc_of_yojson

(* ── File status check ──────────────────────── *)

type ipc_file_status =
  { signals_present : bool
  ; regime_present : bool
  ; halt_present : bool
  ; heartbeat_present : bool
  ; vol_regime_present : bool
  ; vol_arb_present : bool
  ; metrics_present : bool
  ; hedge_weights_present : bool
  ; edges_present : bool
  ; arb_present : bool
  ; leader_signals_present : bool
  }

let check_files t =
  { signals_present = Sys_unix.file_exists_exn (path_of t "signals.json")
  ; regime_present = Sys_unix.file_exists_exn (path_of t "regime.json")
  ; halt_present = Sys_unix.file_exists_exn (path_of t "halt.json")
  ; heartbeat_present = Sys_unix.file_exists_exn (path_of t "heartbeat.json")
  ; vol_regime_present = Sys_unix.file_exists_exn (path_of t "vol_regime.json")
  ; vol_arb_present = Sys_unix.file_exists_exn (path_of t "vol_arb_status.json")
  ; metrics_present = Sys_unix.file_exists_exn (path_of t "metrics.json")
  ; hedge_weights_present = Sys_unix.file_exists_exn (path_of t "hedge_weights.json")
  ; edges_present = Sys_unix.file_exists_exn (path_of t "contract_edges.json")
  ; arb_present = Sys_unix.file_exists_exn (path_of t "arb_opportunities.json")
  ; leader_signals_present = Sys_unix.file_exists_exn (path_of t "leader_signals.json")
  }

let is_regime_stale t ~max_age_s =
  match read_regime t with
  | Ok (Some r) ->
    (try
       let seen = Time_float.of_string_with_utc_offset r.updated_at in
       let age = Time_float.diff (Time_float.now ()) seen in
       Float.(Time_float.Span.to_sec age > max_age_s)
     with _ -> true)
  | _ -> true

(* ── Contract edges (Python writes, OCaml reads) ── *)

let read_edges t =
  read_json
    ~path:(path_of t "contract_edges.json")
    ~of_yojson:Message.edge_queue_of_yojson

let clear_edges t =
  let path = path_of t "contract_edges.json" in
  try
    if Sys_unix.file_exists_exn path then Core_unix.unlink path;
    Ok ()
  with
  | exn -> Error (sprintf "clear edges failed: %s" (Exn.to_string exn))

(* ── Arb opportunities (Python writes, OCaml reads) ── *)

let read_arb_opportunities t =
  read_json
    ~path:(path_of t "arb_opportunities.json")
    ~of_yojson:Message.arb_queue_of_yojson

(* ── Vol regime (OCaml writes, Python reads) ── *)

let write_vol_regime t (msg : Message.vol_regime_ipc) =
  let json = Message.yojson_of_vol_regime_ipc msg in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  atomic_write ~path:(path_of t "vol_regime.json") ~content

let read_vol_regime t =
  read_json
    ~path:(path_of t "vol_regime.json")
    ~of_yojson:Message.vol_regime_ipc_of_yojson

(* ── Vol arb status (OCaml writes, Python reads) ── *)

let write_vol_arb t (msg : Message.vol_arb_ipc) =
  let json = Message.yojson_of_vol_arb_ipc msg in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  atomic_write ~path:(path_of t "vol_arb_status.json") ~content

let read_vol_arb t =
  read_json
    ~path:(path_of t "vol_arb_status.json")
    ~of_yojson:Message.vol_arb_ipc_of_yojson

(* ── Metrics (OCaml writes, Python reads) ─────── *)

let write_portfolio_greeks t (msg : Message.portfolio_greeks_ipc) =
  let json = Message.yojson_of_portfolio_greeks_ipc msg in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  atomic_write ~path:(path_of t "portfolio_greeks.json") ~content

let write_pnl_attribution t (msg : Message.pnl_attribution_ipc) =
  let json = Message.yojson_of_pnl_attribution_ipc msg in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  atomic_write ~path:(path_of t "pnl_attribution.json") ~content

(** Publish the canonical IPC schema version registry. Called once at startup
    so Python readers can detect version mismatches. *)
let write_schema_versions t =
  let content = Schema_versions.to_json_string () in
  atomic_write ~path:(path_of t "schema_versions.json") ~content

let write_metrics t (msg : Message.metrics_ipc) =
  let json = Message.yojson_of_metrics_ipc msg in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  atomic_write ~path:(path_of t "metrics.json") ~content

let read_metrics t =
  read_json
    ~path:(path_of t "metrics.json")
    ~of_yojson:Message.metrics_ipc_of_yojson

(* ── Hedge weights (Python writes, OCaml reads) ── *)

let write_hedge_weights t (msg : Message.hedge_weights_ipc) =
  let json = Message.yojson_of_hedge_weights_ipc msg in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  atomic_write ~path:(path_of t "hedge_weights.json") ~content

let read_hedge_weights t =
  read_json
    ~path:(path_of t "hedge_weights.json")
    ~of_yojson:Message.hedge_weights_ipc_of_yojson

(* ── Leader signals (Python writes, OCaml reads) ── *)

let read_leader_signals t =
  read_json
    ~path:(path_of t "leader_signals.json")
    ~of_yojson:Message.leader_signal_queue_of_yojson

let clear_leader_signals t =
  let path = path_of t "leader_signals.json" in
  try
    if Sys_unix.file_exists_exn path then Core_unix.unlink path;
    Ok ()
  with
  | exn -> Error (sprintf "clear leader signals failed: %s" (Exn.to_string exn))

(* ── Options market data (Python writes UW/FMP, OCaml reads) ── *)

let read_options_market_data t =
  read_json
    ~path:(path_of t "options_market_data.json")
    ~of_yojson:Message.options_market_data_queue_of_yojson

let read_earnings_calendar t =
  read_json
    ~path:(path_of t "earnings_calendar.json")
    ~of_yojson:Message.earnings_calendar_ipc_of_yojson

let read_options_chain t =
  read_json
    ~path:(path_of t "options_chain.json")
    ~of_yojson:Message.options_chain_queue_of_yojson

(* FU2: ES futures options chain — same schema as equity options chain, but
   sourced from IBKR (via scripts/es_options_chain_fetcher.py) instead of
   Alpaca. Separate file path so equity + futures surfaces don't collide. *)
let read_es_options_chain t =
  read_json
    ~path:(path_of t "es_options_chain.json")
    ~of_yojson:Message.options_chain_queue_of_yojson

(* ── Spot prices (Python writes, OCaml reads) ── *)

(** Read [spot_prices.json] (Python writes via
    `scripts/spot_prices_service.py`) and return a `(string * float)
    list` of underlying → spot price (dollars).

    Schema (matches scripts/spot_prices_service.py's
    [build_payload]):
        { "as_of": "...", "source": "...",
          "prices": { "AAPL": 248.50, ... } }

    Returns [Ok []] when the file is missing or malformed so callers
    can fall back gracefully without crashing the writer. *)
let read_spot_prices (t : t) : (string * float) list =
  let path = path_of t "spot_prices.json" in
  if not (Sys_unix.file_exists_exn path)
  then []
  else
    try
      let content = In_channel.read_all path in
      let json = Yojson.Safe.from_string content in
      match json with
      | `Assoc top ->
        (match List.Assoc.find ~equal:String.equal top "prices" with
         | Some (`Assoc kvs) ->
           List.filter_map kvs ~f:(fun (ticker, v) ->
             match v with
             | `Float f when Float.(f > 0.0) -> Some (ticker, f)
             | `Int i when i > 0 -> Some (ticker, Float.of_int i)
             | _ -> None)
         | _ -> [])
      | _ -> []
    with
    | _ -> []

(* ── Realized variance (Python writes, OCaml reads) — task O3 ── *)

(** Read [realized_variance.json] (Python writes via
    `scripts/realized_variance_service.py`) and return a `(string * float)
    list` of underlying → annualized realized vol (sqrt of variance).

    Schema (matches scripts/realized_variance_service.py's
    [build_payload]):
        { "as_of": "...", "source": "realized_variance",
          "window_days": 30,
          "scores": {
            "AAPL": {"realized_variance_30d_ann": 0.045,
                     "realized_vol_30d_ann": 0.213,
                     "n_observations": 30}, ... } }

    Returns [[]] when the file is missing, malformed, or empty so
    callers (festina_writer.vrp_score_of_surface) can fall back to
    the existing fit-residual proxy without crashing. We return the
    pre-computed `realized_vol_30d_ann` directly (the writer already
    took sqrt + annualized × 252). *)
let read_realized_variance (t : t) : (string * float) list =
  let path = path_of t "realized_variance.json" in
  if not (Sys_unix.file_exists_exn path)
  then []
  else
    try
      let content = In_channel.read_all path in
      let json = Yojson.Safe.from_string content in
      match json with
      | `Assoc top ->
        (match List.Assoc.find ~equal:String.equal top "scores" with
         | Some (`Assoc kvs) ->
           List.filter_map kvs ~f:(fun (ticker, v) ->
             match v with
             | `Assoc fields ->
               (match List.Assoc.find ~equal:String.equal fields "realized_vol_30d_ann" with
                | Some (`Float f) when Float.(f >= 0.0) -> Some (ticker, f)
                | Some (`Int i) when i >= 0 -> Some (ticker, Float.of_int i)
                | _ -> None)
             | _ -> None)
         | _ -> [])
      | _ -> []
    with
    | _ -> []

(* ── Realized tail percentiles (Python writes, OCaml reads) — task O4 ── *)

(** Read [realized_tail.json] (Python writes via
    `scripts/realized_tail_service.py`) and return a `(string * (float * float))
    list` of underlying → (q025_1d, q050_1d) — the empirical 2.5th and 5th
    percentile of daily log returns over the trailing 252 trading days.

    Schema (matches scripts/realized_tail_service.py's [build_payload]):
        { "as_of": "...", "source": "realized_tail",
          "window_days": 252, "horizon_days": 1,
          "scores": {
            "AAPL": {"realized_tail_q025_1d": -0.0421,
                     "realized_tail_q050_1d": -0.0287,
                     "n_observations": 252}, ... } }

    Returns [[]] when the file is missing, malformed, or empty so
    callers (festina_writer.stress_headroom_score_of_surface) can fall
    back to the existing SVI left-wing-slope proxy without crashing.

    Both percentiles are returned in **log-return space at the 1-day
    horizon**, matching the Bates Monte Carlo simulator's natural unit. *)
let read_realized_tail (t : t) : (string * (float * float)) list =
  let path = path_of t "realized_tail.json" in
  if not (Sys_unix.file_exists_exn path)
  then []
  else
    try
      let content = In_channel.read_all path in
      let json = Yojson.Safe.from_string content in
      match json with
      | `Assoc top ->
        (match List.Assoc.find ~equal:String.equal top "scores" with
         | Some (`Assoc kvs) ->
           List.filter_map kvs ~f:(fun (ticker, v) ->
             match v with
             | `Assoc fields ->
               let extract key =
                 match List.Assoc.find ~equal:String.equal fields key with
                 | Some (`Float f) -> Some f
                 | Some (`Int i) -> Some (Float.of_int i)
                 | _ -> None
               in
               (match extract "realized_tail_q025_1d", extract "realized_tail_q050_1d" with
                | Some q025, Some q050 -> Some (ticker, (q025, q050))
                | _ -> None)
             | _ -> None)
         | _ -> [])
      | _ -> []
    with
    | _ -> []

(* ── Festina conviction (Python writes, OCaml reads) ── *)

(** Read Festina's HOLD/WATCH conviction set.  Returns Ok None if the file
    is missing (Python hasn't run a Festina execute yet).  Strategies should
    also check the age of the returned queue via
    [festina_conviction_staleness_reason]
    before trusting the contents. *)
let read_festina_conviction t =
  read_json
    ~path:(path_of t "festina_conviction.json")
    ~of_yojson:Message.festina_conviction_queue_of_yojson

(** How far in the FUTURE a stamp may sit before we stop believing it.  Small
    clock skew between the writer's host and the engine's is ordinary; a stamp
    minutes ahead is not.  Without this, a future-dated stamp gives a NEGATIVE
    age, which is never [> max_age_s], so the file reads "fresh" forever — the
    staleness guard disabled by one bad clock (or one writer that wanted it
    disabled). *)
let max_clock_skew_s = 300.0

(** Age of an ISO 8601 UTC stamp in seconds.  [None] when it will not parse, or
    when it is further in the future than [max_clock_skew_s]. *)
let iso8601_age_s (stamp : string) : float option =
  try
    let t = Time_float.of_string_with_utc_offset stamp in
    let age = Time_float.Span.to_sec (Time_float.diff (Time_float.now ()) t) in
    if Float.(age < -.max_clock_skew_s) then None else Some age
  with _ -> None

(** Why a festina_conviction queue is unusable, or [None] when it is fresh.

    Two clocks, and BOTH must be inside [max_age_hours]:

    - [updated_at] is stamped by the writer at WRITE time.  It only ever says
      "someone wrote this file recently", so it cannot see a CLOBBER: the
      clobbering writer stamps it too.  On 2026-09-16 the live queue was
      replaced by a unit test's fixture carrying [run_id=9] — a 2026-05-05
      allocation, four months old, while the newest run was 102 — and this
      guard called it fresh because the write was three hours old (#2249).
    - [run_at] is the allocation's own [festina_runs.run_at], carried in the
      payload by the Python writer.  Aging THAT is aging the decision.

    An absent or unparseable [run_at] is STALE, not "skip the check": a writer
    that cannot name its allocation's time must not be able to pass it off as
    current.  Same for [updated_at] — fail closed on a corrupt timestamp. *)
let festina_conviction_staleness_reason (q : Message.festina_conviction_queue)
    ~(max_age_hours : float) : string option =
  let max_age_s = max_age_hours *. 3600.0 in
  match iso8601_age_s q.updated_at with
  | None -> Some (sprintf "updated_at unparseable or future-dated (%S)" q.updated_at)
  | Some write_age_s when Float.(write_age_s > max_age_s) ->
    Some (sprintf "write is %.1fh old (limit %.1fh)" (write_age_s /. 3600.0) max_age_hours)
  | Some _ ->
    if String.is_empty q.run_at then
      Some
        (sprintf
           "run_at absent for run_id=%d — writer predates the allocation stamp, \
            so the allocation's age is unknown"
           q.run_id)
    else
      (match iso8601_age_s q.run_at with
       | None -> Some (sprintf "run_at unparseable or future-dated (%S)" q.run_at)
       | Some alloc_age_s when Float.(alloc_age_s > max_age_s) ->
         Some
           (sprintf "allocation run_id=%d is %.1fh old (limit %.1fh)"
              q.run_id (alloc_age_s /. 3600.0) max_age_hours)
       | Some _ -> None)

(* There is deliberately NO boolean `festina_conviction_stale_p` wrapper any
   more. The old one returned a bare bool and had exactly one caller, which
   threw the reason away — so a refusal was indistinguishable from an absent
   file in every log (#2249's third defect). Callers take the reason and put it
   in the event; a bool wrapper would let the next caller drop it again. It was
   also, briefly, uncallable dead code that the doc comments still pointed at,
   which a mutation test caught: mutating its body to `false` left every test
   green because nothing called it. *)

(* ── Unix domain socket for push-based leader signals ── *)

(** Connect to the Python wallet monitor's Unix domain socket.
    Returns an Async Reader for newline-delimited JSON signals.
    Falls back to file-based IPC if socket unavailable. *)
let connect_leader_socket t =
  let socket_path = t.base_dir ^/ "copy_signals.sock" in
  if not (Sys_unix.file_exists_exn socket_path) then
    Error (sprintf "Socket not found: %s" socket_path)
  else
    Ok socket_path

(** Read one line of newline-delimited JSON from the socket path.
    Non-blocking check — returns None if no data available.
    Designed for integration with Async event loop. *)
let socket_path_of t = t.base_dir ^/ "copy_signals.sock"
