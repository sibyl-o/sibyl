(** Tests for IPC file-based bridge (positions, halt, signals, heartbeat). *)

open! Core

(* ── Helpers ─────────────────────────────────── *)

let tmp_base () =
  (* mkdtemp guarantees a fresh, atomic path. Previous Random.int scheme
     collided with stale /tmp dirs from earlier CI runs on the same
     gh-runner — test_*_corrupt's malformed JSON would be seen by
     test_*_missing's "read returns None" assertion, flaking the suite. *)
  Core_unix.mkdtemp (Stdlib.Filename.get_temp_dir_name () ^/ "sibyl_dx_test_ipc_")

let make_bridge () =
  let base_dir = tmp_base () in
  Sibyl_ipc.Bridge.create ~base_dir ()

let now_iso () =
  let now = Time_float.now () in
  Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc

(* ── Test 1: Create makes dir ────────────────── *)

let test_create_makes_dir () =
  let base_dir = sprintf "/tmp/sibyl_dx_test_create_%d" (Random.int 100000) in
  let _bridge = Sibyl_ipc.Bridge.create ~base_dir () in
  Alcotest.(check bool) "dir exists" true (Sys_unix.file_exists_exn base_dir)

(* ── Test 2: Write/read positions ────────────── *)

let test_write_read_positions () =
  let bridge = make_bridge () in
  let ledger : Sibyl_ipc.Message.position_ledger =
    { positions =
        [ { instrument = "BTC-PERPETUAL"
          ; quantity = 5
          ; avg_price_cents = 9500_00
          ; delta = 5.0
          ; updated_at = now_iso ()
          ; asset_class = None
          } ]
    ; total_equity_cents = 10_000_00
    ; net_delta = 5.0
    ; updated_at = now_iso ()
    ; source = "dx"
    ; correlation_id = None
    }
  in
  (match Sibyl_ipc.Bridge.write_positions bridge ledger with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_positions bridge with
  | Ok (Some loaded) ->
    Alcotest.(check int) "equity" 10_000_00 loaded.total_equity_cents;
    Alcotest.(check int) "1 position" 1 (List.length loaded.positions);
    let p = List.hd_exn loaded.positions in
    Alcotest.(check string) "instrument" "BTC-PERPETUAL" p.instrument;
    Alcotest.(check int) "qty" 5 p.quantity
  | Ok None -> Alcotest.fail "expected Some"
  | Error e -> Alcotest.fail e

(* ── Test 3: Read positions missing → None ───── *)

let test_read_positions_missing () =
  let bridge = make_bridge () in
  match Sibyl_ipc.Bridge.read_positions bridge with
  | Ok None -> ()
  | Ok (Some _) -> Alcotest.fail "expected None"
  | Error e -> Alcotest.fail e

(* ── Test 4: Positions atomic (no .tmp left) ─── *)

let test_positions_atomic () =
  let bridge = make_bridge () in
  let ledger : Sibyl_ipc.Message.position_ledger =
    { positions = []; total_equity_cents = 0; net_delta = 0.0
    ; updated_at = now_iso (); source = "dx"; correlation_id = None }
  in
  (match Sibyl_ipc.Bridge.write_positions bridge ledger with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  let tmp_path = bridge.base_dir ^/ "positions.json.tmp" in
  Alcotest.(check bool) "no tmp file" false (Sys_unix.file_exists_exn tmp_path)

(* ── Test 5: Write/read halt ─────────────────── *)

let test_write_read_halt () =
  let bridge = make_bridge () in
  (match Sibyl_ipc.Bridge.write_halt bridge ~reason:"emergency stop" with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_halt bridge with
  | Ok (Some halt) ->
    Alcotest.(check bool) "halted" true halt.halted;
    Alcotest.(check string) "reason" "emergency stop" halt.reason;
    Alcotest.(check string) "source" "dx" halt.source
  | Ok None -> Alcotest.fail "expected Some halt"
  | Error e -> Alcotest.fail e

(* ── Test 6: Clear halt ──────────────────────── *)

let test_clear_halt () =
  let bridge = make_bridge () in
  (match Sibyl_ipc.Bridge.write_halt bridge ~reason:"test" with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  (match Sibyl_ipc.Bridge.clear_halt bridge with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_halt bridge with
  | Ok None -> ()  (* expected — file removed *)
  | Ok (Some _) -> Alcotest.fail "halt should be cleared"
  | Error e -> Alcotest.fail e

(* ── Test 7: Read halt missing → None ────────── *)

let test_read_halt_missing () =
  let bridge = make_bridge () in
  match Sibyl_ipc.Bridge.read_halt bridge with
  | Ok None -> ()
  | Ok (Some _) -> Alcotest.fail "expected None"
  | Error e -> Alcotest.fail e

(* ── Test 8: Write/read signals ──────────────── *)

let test_write_read_signals () =
  let bridge = make_bridge () in
  (* Simulate Python writing signals by writing the file directly *)
  let queue : Sibyl_ipc.Message.signal_queue =
    { signals =
        [ { instrument = "BTC-26SEP25-100000-C"
          ; side = "BUY"
          ; confidence = 0.85
          ; regime = 0
          ; source = "crypto_v6"
          ; created_at = now_iso ()
          } ]
    ; updated_at = now_iso ()
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_signal_queue queue in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = bridge.base_dir ^/ "signals.json" in
  Out_channel.write_all path ~data:content;
  match Sibyl_ipc.Bridge.read_signals bridge with
  | Ok (Some loaded) ->
    Alcotest.(check int) "1 signal" 1 (List.length loaded.signals);
    let s = List.hd_exn loaded.signals in
    Alcotest.(check string) "side" "BUY" s.side;
    Alcotest.(check string) "source" "crypto_v6" s.source
  | Ok None -> Alcotest.fail "expected Some"
  | Error e -> Alcotest.fail e

(* ── Test 9: Clear signals ───────────────────── *)

let test_clear_signals () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "signals.json" in
  Out_channel.write_all path ~data:"{\"signals\":[],\"updated_at\":\"now\"}";
  (match Sibyl_ipc.Bridge.clear_signals bridge with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_signals bridge with
  | Ok None -> ()
  | Ok (Some _) -> Alcotest.fail "expected None"
  | Error e -> Alcotest.fail e

(* ── Test 10: Heartbeat write ────────────────── *)

let test_heartbeat_write () =
  let bridge = make_bridge () in
  (match Sibyl_ipc.Bridge.write_heartbeat bridge with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  let path = bridge.base_dir ^/ "heartbeat.json" in
  Alcotest.(check bool) "file exists" true (Sys_unix.file_exists_exn path);
  let content = In_channel.read_all path in
  let json = Yojson.Safe.from_string content in
  match json with
  | `Assoc fields ->
    Alcotest.(check bool) "has dx_last_seen" true
      (List.exists fields ~f:(fun (k, _) -> String.equal k "dx_last_seen"))
  | _ -> Alcotest.fail "expected object"

(* ── Test 11: Sibyl alive true ───────────────── *)

let test_sibyl_alive_true () =
  let bridge = make_bridge () in
  (* Write heartbeat with recent sibyl timestamp *)
  let hb : Sibyl_ipc.Message.heartbeat =
    { dx_last_seen = None
    ; sibyl_last_seen = Some (now_iso ())
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_heartbeat hb in
  let path = bridge.base_dir ^/ "heartbeat.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json);
  Alcotest.(check bool) "alive" true
    (Sibyl_ipc.Bridge.check_sibyl_alive bridge ~max_age_s:60.0)

(* ── Test 12: Sibyl alive stale ──────────────── *)

let test_sibyl_alive_stale () =
  let bridge = make_bridge () in
  (* Write heartbeat with old timestamp *)
  let old_time =
    Time_float.sub (Time_float.now ()) (Time_float.Span.of_sec 120.0)
  in
  let hb : Sibyl_ipc.Message.heartbeat =
    { dx_last_seen = None
    ; sibyl_last_seen =
        Some (Time_float.to_string_iso8601_basic old_time ~zone:Time_float.Zone.utc)
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_heartbeat hb in
  let path = bridge.base_dir ^/ "heartbeat.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json);
  Alcotest.(check bool) "stale" false
    (Sibyl_ipc.Bridge.check_sibyl_alive bridge ~max_age_s:60.0)

(* ── Test 13: Sibyl alive missing → false ────── *)

let test_sibyl_alive_missing () =
  let bridge = make_bridge () in
  Alcotest.(check bool) "missing" false
    (Sibyl_ipc.Bridge.check_sibyl_alive bridge ~max_age_s:60.0)

(* ── Test 14: Halt trips kill switch ─────────── *)

let test_halt_trips_kill_switch () =
  let bridge = make_bridge () in
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  (* Write halt sentinel *)
  (match Sibyl_ipc.Bridge.write_halt bridge ~reason:"python model error" with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  (* Read halt and trip kill switch (what trader loop does) *)
  (match Sibyl_ipc.Bridge.read_halt bridge with
   | Ok (Some halt) when halt.halted ->
     Sibyl_risk.Kill_switch.trip ks
       ~reason:(sprintf "IPC halt: %s" halt.reason)
   | _ -> ());
  Alcotest.(check bool) "killed" true (Sibyl_risk.Kill_switch.is_killed ks);
  let reason = Option.value_exn (Sibyl_risk.Kill_switch.reason ks) in
  Alcotest.(check bool) "reason has IPC" true
    (String.is_substring reason ~substring:"IPC halt")

(* ── Test 15: Kill switch writes halt ────────── *)

let test_kill_switch_writes_halt () =
  let bridge = make_bridge () in
  let ks = Sibyl_risk.Kill_switch.create_simple () in
  Sibyl_risk.Kill_switch.trip ks ~reason:"drawdown breach";
  (* On kill switch trip, write halt sentinel (what trader loop does) *)
  if Sibyl_risk.Kill_switch.is_killed ks then
    (match Sibyl_ipc.Bridge.write_halt bridge
             ~reason:(Option.value_exn (Sibyl_risk.Kill_switch.reason ks)) with
     | Ok () -> ()
     | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_halt bridge with
  | Ok (Some halt) ->
    Alcotest.(check bool) "halted" true halt.halted;
    Alcotest.(check string) "reason" "drawdown breach" halt.reason
  | _ -> Alcotest.fail "halt should exist"

(* ── Test 16: Positions update on fill ───────── *)

let test_positions_update_on_fill () =
  let bridge = make_bridge () in
  (* Initial empty positions *)
  let ledger : Sibyl_ipc.Message.position_ledger =
    { positions = []; total_equity_cents = 10_000_00; net_delta = 0.0
    ; updated_at = now_iso (); source = "dx"; correlation_id = None }
  in
  (match Sibyl_ipc.Bridge.write_positions bridge ledger with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  (* After fill, write updated positions *)
  let updated : Sibyl_ipc.Message.position_ledger =
    { positions =
        [ { instrument = "BTC-PERPETUAL"; quantity = 3
          ; avg_price_cents = 9500_00; delta = 3.0
          ; updated_at = now_iso (); asset_class = None } ]
    ; total_equity_cents = 10_000_00; net_delta = 3.0
    ; updated_at = now_iso (); source = "dx"; correlation_id = None }
  in
  (match Sibyl_ipc.Bridge.write_positions bridge updated with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_positions bridge with
  | Ok (Some loaded) ->
    Alcotest.(check int) "1 position" 1 (List.length loaded.positions)
  | _ -> Alcotest.fail "expected positions"

(* ── Test 17: Multiple positions ─────────────── *)

let test_multiple_positions () =
  let bridge = make_bridge () in
  let ledger : Sibyl_ipc.Message.position_ledger =
    { positions =
        [ { instrument = "BTC-PERPETUAL"; quantity = 5
          ; avg_price_cents = 9500_00; delta = 5.0; updated_at = now_iso ()
          ; asset_class = None }
        ; { instrument = "ETH-PERPETUAL"; quantity = -2
          ; avg_price_cents = 3500_00; delta = -2.0; updated_at = now_iso ()
          ; asset_class = None }
        ; { instrument = "BTC-26SEP25-100000-C"; quantity = 10
          ; avg_price_cents = 500_00; delta = 4.5; updated_at = now_iso ()
          ; asset_class = Some "us_option" }
        ]
    ; total_equity_cents = 15_000_00; net_delta = 7.5
    ; updated_at = now_iso (); source = "dx"; correlation_id = None }
  in
  (match Sibyl_ipc.Bridge.write_positions bridge ledger with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_positions bridge with
  | Ok (Some loaded) ->
    Alcotest.(check int) "3 positions" 3 (List.length loaded.positions)
  | _ -> Alcotest.fail "expected 3 positions"

(* ── Test 18: Signal queue multiple ──────────── *)

let test_signal_queue_multiple () =
  let bridge = make_bridge () in
  let queue : Sibyl_ipc.Message.signal_queue =
    { signals =
        [ { instrument = "BTC-PERPETUAL"; side = "BUY"; confidence = 0.9
          ; regime = 0; source = "crypto_v6"; created_at = now_iso () }
        ; { instrument = "ETH-PERPETUAL"; side = "SELL"; confidence = 0.75
          ; regime = 2; source = "crypto_v6"; created_at = now_iso () }
        ]
    ; updated_at = now_iso ()
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_signal_queue queue in
  let path = bridge.base_dir ^/ "signals.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json);
  match Sibyl_ipc.Bridge.read_signals bridge with
  | Ok (Some loaded) ->
    Alcotest.(check int) "2 signals" 2 (List.length loaded.signals)
  | _ -> Alcotest.fail "expected 2 signals"

(* ── Test 19: Corrupt JSON handled ───────────── *)

let test_corrupt_json_handled () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "positions.json" in
  Out_channel.write_all path ~data:"{ not valid json !!!";
  match Sibyl_ipc.Bridge.read_positions bridge with
  | Error _ -> ()  (* expected *)
  | Ok _ -> Alcotest.fail "should be Error for corrupt JSON"

(* ── Test 20: Concurrent writes safe ─────────── *)

let test_concurrent_writes_safe () =
  let bridge = make_bridge () in
  (* Two successive writes should not corrupt the file *)
  let ledger1 : Sibyl_ipc.Message.position_ledger =
    { positions =
        [ { instrument = "BTC-PERPETUAL"; quantity = 1
          ; avg_price_cents = 9000_00; delta = 1.0; updated_at = now_iso ()
          ; asset_class = None } ]
    ; total_equity_cents = 10_000_00; net_delta = 1.0
    ; updated_at = now_iso (); source = "dx"; correlation_id = None }
  in
  let ledger2 : Sibyl_ipc.Message.position_ledger =
    { positions =
        [ { instrument = "BTC-PERPETUAL"; quantity = 2
          ; avg_price_cents = 9500_00; delta = 2.0; updated_at = now_iso ()
          ; asset_class = None } ]
    ; total_equity_cents = 11_000_00; net_delta = 2.0
    ; updated_at = now_iso (); source = "dx"; correlation_id = None }
  in
  (match Sibyl_ipc.Bridge.write_positions bridge ledger1 with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  (match Sibyl_ipc.Bridge.write_positions bridge ledger2 with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_ipc.Bridge.read_positions bridge with
  | Ok (Some loaded) ->
    (* Should see the second write's data *)
    Alcotest.(check int) "equity from second write" 11_000_00
      loaded.total_equity_cents;
    let p = List.hd_exn loaded.positions in
    Alcotest.(check int) "qty from second write" 2 p.quantity
  | _ -> Alcotest.fail "expected valid position data"

(* ── Test 21: Read regime missing → None ────── *)

let test_read_regime_missing () =
  let bridge = make_bridge () in
  match Sibyl_ipc.Bridge.read_regime bridge with
  | Ok None -> ()
  | Ok (Some _) -> Alcotest.fail "expected None"
  | Error e -> Alcotest.fail e

(* ── Test 22: Read regime parses valid JSON ─── *)

let test_read_regime_valid () =
  let bridge = make_bridge () in
  let regime : Sibyl_ipc.Message.regime_ipc =
    { direction = 0
    ; direction_probs = [ 0.70; 0.20; 0.10 ]
    ; realized_vol_24h = 0.42
    ; updated_at = now_iso ()
    ; source = "hmm_v1"
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_regime_ipc regime in
  let path = bridge.base_dir ^/ "regime.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json);
  match Sibyl_ipc.Bridge.read_regime bridge with
  | Ok (Some loaded) ->
    Alcotest.(check int) "direction" 0 loaded.direction;
    Alcotest.(check int) "3 probs" 3 (List.length loaded.direction_probs);
    Alcotest.(check (float 0.001)) "vol" 0.42 loaded.realized_vol_24h;
    Alcotest.(check string) "source" "hmm_v1" loaded.source
  | Ok None -> Alcotest.fail "expected Some"
  | Error e -> Alcotest.fail e

let test_simultaneous_atomic_writes () =
  let base_dir = tmp_base () in
  let path = base_dir ^/ "race.json" in
  let payloads = List.init 8 ~f:(fun i ->
    Yojson.Safe.to_string (`Assoc ["writer", `Int i; "payload", `String (String.make 65536 (Char.of_int_exn (65+i)))])) in
  Result.ok_or_failwith (Sibyl_ipc.Bridge.atomic_write ~path ~content:(List.hd_exn payloads));
  let ready = Stdlib.Atomic.make 0 in
  let domains = List.map payloads ~f:(fun content -> Stdlib.Domain.spawn (fun () ->
    Stdlib.Atomic.incr ready;
    while Stdlib.Atomic.get ready < 8 do Stdlib.Domain.cpu_relax () done;
    let failures = ref 0 in
    for _j = 1 to 40 do
      (match Sibyl_ipc.Bridge.atomic_write ~path ~content with
       | Error _ -> Int.incr failures | Ok () -> ());
      let observed = In_channel.read_all path in
      if not (List.mem payloads observed ~equal:String.equal) then Int.incr failures
    done;
    !failures)) in
  let failures = List.sum (module Int) domains ~f:Stdlib.Domain.join in
  Alcotest.(check int) "all writes and reads are complete" 0 failures;
  Alcotest.(check (list string)) "no abandoned staging files" ["race.json"]
    (Sys_unix.ls_dir base_dir |> List.sort ~compare:String.compare)

let test_failed_atomic_write_cleans_staging () =
  let base_dir = tmp_base () in
  let destination = base_dir ^/ "directory" in
  Core_unix.mkdir destination;
  (match Sibyl_ipc.Bridge.atomic_write ~path:destination ~content:"cannot replace directory" with
   | Error _ -> () | Ok () -> Alcotest.fail "expected rename failure");
  Alcotest.(check (list string)) "only original destination remains" ["directory"]
    (Sys_unix.ls_dir base_dir |> List.sort ~compare:String.compare)

(* ── Test 23: Read regime corrupt → Error ───── *)

let test_read_regime_corrupt () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "regime.json" in
  Out_channel.write_all path ~data:"{ not valid json !!!";
  match Sibyl_ipc.Bridge.read_regime bridge with
  | Error _ -> ()
  | Ok _ -> Alcotest.fail "should be Error for corrupt JSON"

(* ── Test 24: Regime stale with old timestamp ── *)

let test_regime_stale_old () =
  let bridge = make_bridge () in
  let regime : Sibyl_ipc.Message.regime_ipc =
    { direction = 1
    ; direction_probs = [ 0.20; 0.60; 0.20 ]
    ; realized_vol_24h = 0.35
    ; updated_at = "2020-01-01T00:00:00Z"
    ; source = "hmm_v1"
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_regime_ipc regime in
  let path = bridge.base_dir ^/ "regime.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json);
  Alcotest.(check bool) "stale" true
    (Sibyl_ipc.Bridge.is_regime_stale bridge ~max_age_s:60.0)

(* ── Test 25: Regime fresh with recent timestamp *)

let test_regime_fresh () =
  let bridge = make_bridge () in
  let regime : Sibyl_ipc.Message.regime_ipc =
    { direction = 0
    ; direction_probs = [ 0.70; 0.20; 0.10 ]
    ; realized_vol_24h = 0.42
    ; updated_at = now_iso ()
    ; source = "hmm_v1"
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_regime_ipc regime in
  let path = bridge.base_dir ^/ "regime.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json);
  Alcotest.(check bool) "fresh" false
    (Sibyl_ipc.Bridge.is_regime_stale bridge ~max_age_s:60.0)

(* ── Test 26: Regime stale when no file ──────── *)

let test_regime_stale_missing () =
  let bridge = make_bridge () in
  Alcotest.(check bool) "stale (missing)" true
    (Sibyl_ipc.Bridge.is_regime_stale bridge ~max_age_s:60.0)

(* ── Test 27: check_files all missing ────────── *)

let test_check_files_all_missing () =
  let bridge = make_bridge () in
  let status = Sibyl_ipc.Bridge.check_files bridge in
  Alcotest.(check bool) "signals" false status.signals_present;
  Alcotest.(check bool) "regime" false status.regime_present;
  Alcotest.(check bool) "halt" false status.halt_present;
  Alcotest.(check bool) "heartbeat" false status.heartbeat_present;
  Alcotest.(check bool) "vol_regime" false status.vol_regime_present;
  Alcotest.(check bool) "vol_arb" false status.vol_arb_present;
  Alcotest.(check bool) "edges" false status.edges_present;
  Alcotest.(check bool) "arb" false status.arb_present;
  Alcotest.(check bool) "leader_signals" false status.leader_signals_present

(* ── Test 28: check_files signals present ──── *)

let test_check_files_signals_present () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "signals.json" in
  Out_channel.write_all path ~data:"{\"signals\":[],\"updated_at\":\"now\"}";
  let status = Sibyl_ipc.Bridge.check_files bridge in
  Alcotest.(check bool) "signals present" true status.signals_present;
  Alcotest.(check bool) "regime absent" false status.regime_present

(* ── Test 29: check_files halt present ─────── *)

let test_check_files_halt_present () =
  let bridge = make_bridge () in
  (match Sibyl_ipc.Bridge.write_halt bridge ~reason:"test" with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  let status = Sibyl_ipc.Bridge.check_files bridge in
  Alcotest.(check bool) "halt present" true status.halt_present;
  Alcotest.(check bool) "heartbeat absent" false status.heartbeat_present

(* ── Test 30: heartbeat stale via check_sibyl_alive *)

let test_heartbeat_stale_check () =
  let bridge = make_bridge () in
  let old_time =
    Time_float.sub (Time_float.now ()) (Time_float.Span.of_sec 300.0)
  in
  let hb : Sibyl_ipc.Message.heartbeat =
    { dx_last_seen = None
    ; sibyl_last_seen =
        Some (Time_float.to_string_iso8601_basic old_time ~zone:Time_float.Zone.utc)
    ; correlation_id = None
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_heartbeat hb in
  let path = bridge.base_dir ^/ "heartbeat.json" in
  Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json);
  Alcotest.(check bool) "stale at 60s" false
    (Sibyl_ipc.Bridge.check_sibyl_alive bridge ~max_age_s:60.0);
  let status = Sibyl_ipc.Bridge.check_files bridge in
  Alcotest.(check bool) "heartbeat file exists" true status.heartbeat_present

(* ── Test 31: Symlink rejected ──────────────── *)

let test_symlink_rejected () =
  let target = sprintf "/tmp/sibyl_dx_test_target_%d" (Random.int 100000) in
  let link = sprintf "/tmp/sibyl_dx_test_link_%d" (Random.int 100000) in
  Core_unix.mkdir_p target;
  Core_unix.symlink ~target ~link_name:link;
  (try
     let _bridge = Sibyl_ipc.Bridge.create ~base_dir:link () in
     Alcotest.fail "should reject symlink"
   with
   | Failure msg ->
     Alcotest.(check bool) "mentions symlink" true
       (String.is_substring msg ~substring:"symlink"));
  (* Cleanup *)
  Core_unix.unlink link;
  Core_unix.rmdir target

(* ── Test 32: New dir gets 0o700 permissions ── *)

let test_new_dir_0700 () =
  let base_dir = sprintf "/tmp/sibyl_dx_test_perm_%d" (Random.int 100000) in
  let _bridge = Sibyl_ipc.Bridge.create ~base_dir () in
  let st = Core_unix.lstat base_dir in
  Alcotest.(check int) "mode 0700" 0o700 (st.st_perm land 0o777)

(* ── Test 33: Existing dir tightened to 0o700 ── *)

let test_existing_dir_tightened () =
  let base_dir = sprintf "/tmp/sibyl_dx_test_loose_%d" (Random.int 100000) in
  Core_unix.mkdir_p base_dir;
  Core_unix.chmod base_dir ~perm:0o755;
  let _bridge = Sibyl_ipc.Bridge.create ~base_dir () in
  let st = Core_unix.lstat base_dir in
  Alcotest.(check int) "tightened to 0700" 0o700 (st.st_perm land 0o777)

(* ── Test 34: atomic_write self-heals a wiped/missing parent dir ── *)

let test_atomic_write_self_heals_missing_dir () =
  (* Simulates a wiped tmpfs /tmp/sibyl-dx: the parent directory of `path`
     does not exist at all. Previously this returned Error forever (every
     engine-owned write — heartbeat/halt/greeks/vol_regime — would fail
     until an operator manually recreated the dir); atomic_write should now
     self-heal by recreating the parent, then succeed. *)
  let base_dir = Core_unix.mkdtemp "/tmp/sibyl_dx_test_selfheal_" in
  let missing_subdir = base_dir ^/ "nonexistent_subdir" in
  Alcotest.(check bool) "subdir does not exist yet" false
    (Sys_unix.file_exists_exn missing_subdir);
  let path = missing_subdir ^/ "heartbeat.json" in
  (match Sibyl_ipc.Bridge.atomic_write ~path ~content:"x" with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  Alcotest.(check bool) "subdir was created" true
    (Sys_unix.file_exists_exn missing_subdir);
  Alcotest.(check bool) "file exists" true (Sys_unix.file_exists_exn path);
  Alcotest.(check string) "content" "x" (In_channel.read_all path)

(* ── Spot prices (Python writes, OCaml reads) ─ *)

let test_spot_prices_missing_returns_empty () =
  let bridge = make_bridge () in
  (* No file written → graceful empty list (so a writer that runs before
     spot_prices_service.py boots doesn't crash, just falls back).
     Defensive pre-unlink: gmk parallel-runner pool occasionally races
     mkdtemp + parallel suites; ensure no file shadows this assertion. *)
  let path = bridge.base_dir ^/ "spot_prices.json" in
  (try Core_unix.unlink path with _ -> ());
  Alcotest.(check int) "no rows" 0 (List.length (Sibyl_ipc.Bridge.read_spot_prices bridge))

let test_spot_prices_valid_round_trips () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "spot_prices.json" in
  let payload =
    {|{"as_of": "2026-05-17T18:42:00.000Z", "source": "alpaca",
       "prices": {"AAPL": 248.50, "SPY": 654.32, "MSFT": 421.10}}|}
  in
  Out_channel.write_all path ~data:payload;
  let rows = Sibyl_ipc.Bridge.read_spot_prices bridge in
  Alcotest.(check int) "3 rows" 3 (List.length rows);
  let tbl = Hashtbl.of_alist_exn (module String) rows in
  Alcotest.(check (float 0.001)) "AAPL" 248.50 (Hashtbl.find_exn tbl "AAPL");
  Alcotest.(check (float 0.001)) "SPY" 654.32 (Hashtbl.find_exn tbl "SPY")

let test_spot_prices_corrupt_json_returns_empty () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "spot_prices.json" in
  Out_channel.write_all path ~data:"{ not valid json !!!";
  (* Same graceful-empty contract as missing — never crash the OCaml
     writer on bad input from the Python side. *)
  Alcotest.(check int) "no rows" 0 (List.length (Sibyl_ipc.Bridge.read_spot_prices bridge))

let test_spot_prices_filters_non_positive () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "spot_prices.json" in
  let payload =
    {|{"prices": {"GOOD": 100.0, "ZERO": 0.0, "NEG": -5.0, "STR": "nope", "INT_OK": 42}}|}
  in
  Out_channel.write_all path ~data:payload;
  let rows = Sibyl_ipc.Bridge.read_spot_prices bridge in
  let tbl = Hashtbl.of_alist_exn (module String) rows in
  Alcotest.(check bool) "GOOD kept" true (Hashtbl.mem tbl "GOOD");
  Alcotest.(check bool) "INT_OK coerced from int" true (Hashtbl.mem tbl "INT_OK");
  Alcotest.(check (float 0.001)) "INT_OK value" 42.0 (Hashtbl.find_exn tbl "INT_OK");
  Alcotest.(check bool) "ZERO filtered" false (Hashtbl.mem tbl "ZERO");
  Alcotest.(check bool) "NEG filtered" false (Hashtbl.mem tbl "NEG");
  Alcotest.(check bool) "STR filtered" false (Hashtbl.mem tbl "STR")

(* ── Runner ─────────────────────────────────── *)

let test_heartbeat_reader_invalid () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "heartbeat.json" in
  List.iter ["2099-01-01T00:00:00Z"; "bad"; "2026-09-17T12:00:00"] ~f:(fun stamp ->
    Out_channel.write_all path ~data:(Yojson.Safe.to_string (`Assoc ["sibyl_last_seen", `String stamp]));
    Alcotest.(check bool) "invalid/future timestamp" false
      (Sibyl_ipc.Bridge.check_sibyl_alive bridge ~max_age_s:60.));
  Out_channel.write_all path ~data:(Yojson.Safe.to_string (`Assoc ["sibyl_last_seen", `String (now_iso ())]));
  List.iter [0.; -1.; Float.nan; Float.infinity] ~f:(fun max_age_s ->
    Alcotest.(check bool) "invalid TTL" false (Sibyl_ipc.Bridge.check_sibyl_alive bridge ~max_age_s))

let test_heartbeat_corrupt_refused () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "heartbeat.json" in
  List.iter ["broken"; "[]"; {|{"sibyl_last_seen":42}|}] ~f:(fun payload ->
    Out_channel.write_all path ~data:payload;
    Alcotest.(check bool) "write refuses corrupt peer proof" true
      (Result.is_error (Sibyl_ipc.Bridge.write_heartbeat bridge));
    Alcotest.(check string) "unchanged" payload (In_channel.read_all path);
    Alcotest.(check bool) "corrupt never alive" false
      (Sibyl_ipc.Bridge.check_sibyl_alive bridge ~max_age_s:60.));
  Core_unix.unlink path;
  Core_unix.mkfifo path ~perm:0o600;
  Alcotest.(check bool) "FIFO refused without opening" true
    (Result.is_error (Sibyl_ipc.Bridge.write_heartbeat bridge));
  Alcotest.(check bool) "FIFO never alive" false
    (Sibyl_ipc.Bridge.check_sibyl_alive bridge ~max_age_s:60.)

let test_heartbeat_domains_and_exception_release () =
  let bridge = make_bridge () in
  let first_inside = Atomic.make false and release = Atomic.make false in
  let owner = Domain.spawn (fun () -> Sibyl_ipc.Bridge.with_heartbeat_lock bridge ~f:(fun () ->
    Atomic.set first_inside true;
    while not (Atomic.get release) do ignore (Core_unix.nanosleep 0.001 : float) done)) in
  let ready_deadline = Time_float.add (Time_float.now ()) (Time_float.Span.of_sec 2.) in
  while not (Atomic.get first_inside) && Time_float.(now () < ready_deadline) do
    ignore (Core_unix.nanosleep 0.001 : float) done;
  if not (Atomic.get first_inside) then begin
    Atomic.set release true;
    ignore (Domain.join owner : (unit, string) Result.t);
    Alcotest.fail "lock holder did not enter within 2s"
  end;
  let before = Time_float.now () in
  let blocked = Sibyl_ipc.Bridge.write_heartbeat bridge in
  Atomic.set release true;
  ignore (Domain.join owner : (unit, string) Result.t);
  Alcotest.(check bool) "separate domain cannot bypass held lock" true (Result.is_error blocked);
  Alcotest.(check bool) "bounded wait" true
    Float.(Time_float.Span.to_sec (Time_float.diff (Time_float.now ()) before) < 2.);
  Alcotest.(check bool) "no publication on timeout" false
    (Sys_unix.file_exists_exn (bridge.base_dir ^/ "heartbeat.json"));
  Alcotest.(check bool) "exception returns error" true
    (Result.is_error (Sibyl_ipc.Bridge.with_heartbeat_lock bridge ~f:(fun () -> failwith "injected")));
  Alcotest.(check bool) "exception releases lock" true
    (Result.is_ok (Sibyl_ipc.Bridge.write_heartbeat bridge));
  let lock = bridge.base_dir ^/ ".heartbeat.lock" in
  let inode = (Core_unix.stat lock).st_ino in
  Core_unix.utimes lock ~access:0. ~modif:0.;
  Sibyl_ipc.Bridge.cleanup_stale ~base_dir:bridge.base_dir ~max_age_s:1.;
  Alcotest.(check int) "cleanup preserves lock inode" inode (Core_unix.stat lock).st_ino

let () =
  let args = Sys.get_argv () in
  if Array.length args = 3 && String.equal args.(1) "heartbeat-write" then begin
    let bridge = Sibyl_ipc.Bridge.create ~base_dir:args.(2) () in
    printf "ATTEMPT\n%!";
    match Sibyl_ipc.Bridge.write_heartbeat bridge with
    | Ok () -> printf "WRITTEN\n%!"
    | Error reason -> eprintf "%s\n%!" reason; exit 1
  end else
  Alcotest.run
    "ipc_bridge"
    [ ( "setup"
      , [ Alcotest.test_case "create_makes_dir" `Quick test_create_makes_dir ] )
    ; ( "positions"
      , [ Alcotest.test_case "write_read" `Quick test_write_read_positions
        ; Alcotest.test_case "missing" `Quick test_read_positions_missing
        ; Alcotest.test_case "atomic" `Quick test_positions_atomic
        ; Alcotest.test_case "update_on_fill" `Quick test_positions_update_on_fill
        ; Alcotest.test_case "multiple" `Quick test_multiple_positions
        ] )
    ; ( "halt"
      , [ Alcotest.test_case "write_read" `Quick test_write_read_halt
        ; Alcotest.test_case "clear" `Quick test_clear_halt
        ; Alcotest.test_case "missing" `Quick test_read_halt_missing
        ] )
    ; ( "signals"
      , [ Alcotest.test_case "write_read" `Quick test_write_read_signals
        ; Alcotest.test_case "clear" `Quick test_clear_signals
        ; Alcotest.test_case "multiple" `Quick test_signal_queue_multiple
        ] )
    ; ( "heartbeat"
      , [ Alcotest.test_case "write" `Quick test_heartbeat_write
        ; Alcotest.test_case "alive_true" `Quick test_sibyl_alive_true
        ; Alcotest.test_case "alive_stale" `Quick test_sibyl_alive_stale
        ; Alcotest.test_case "alive_missing" `Quick test_sibyl_alive_missing
        ; Alcotest.test_case "invalid_reader" `Quick test_heartbeat_reader_invalid
        ; Alcotest.test_case "corrupt_nonregular" `Quick test_heartbeat_corrupt_refused
        ; Alcotest.test_case "domains_timeout_release" `Quick test_heartbeat_domains_and_exception_release
        ] )
    ; ( "integration"
      , [ Alcotest.test_case "halt_trips_ks" `Quick test_halt_trips_kill_switch
        ; Alcotest.test_case "ks_writes_halt" `Quick test_kill_switch_writes_halt
        ] )
    ; ( "regime"
      , [ Alcotest.test_case "missing" `Quick test_read_regime_missing
        ; Alcotest.test_case "valid" `Quick test_read_regime_valid
        ; Alcotest.test_case "corrupt" `Quick test_read_regime_corrupt
        ; Alcotest.test_case "stale_old" `Quick test_regime_stale_old
        ; Alcotest.test_case "fresh" `Quick test_regime_fresh
        ; Alcotest.test_case "stale_missing" `Quick test_regime_stale_missing
        ] )
    ; ( "check_files"
      , [ Alcotest.test_case "all_missing" `Quick test_check_files_all_missing
        ; Alcotest.test_case "signals_present" `Quick test_check_files_signals_present
        ; Alcotest.test_case "halt_present" `Quick test_check_files_halt_present
        ; Alcotest.test_case "heartbeat_stale" `Quick test_heartbeat_stale_check
        ] )
    ; ( "edge"
      , [ Alcotest.test_case "corrupt_json" `Quick test_corrupt_json_handled
        ; Alcotest.test_case "concurrent" `Quick test_concurrent_writes_safe
        ; Alcotest.test_case "simultaneous_atomic" `Quick test_simultaneous_atomic_writes
        ; Alcotest.test_case "failed_atomic_cleanup" `Quick test_failed_atomic_write_cleans_staging
        ] )
    ; ( "security"
      , [ Alcotest.test_case "symlink_rejected" `Quick test_symlink_rejected
        ; Alcotest.test_case "new_dir_0700" `Quick test_new_dir_0700
        ; Alcotest.test_case "existing_tightened" `Quick test_existing_dir_tightened
        ] )
    ; ( "self_heal"
      , [ Alcotest.test_case "atomic_write_missing_dir" `Quick
            test_atomic_write_self_heals_missing_dir
        ] )
    ; ( "spot_prices"
      , [ Alcotest.test_case "missing_empty" `Quick test_spot_prices_missing_returns_empty
        ; Alcotest.test_case "valid_round_trips" `Quick test_spot_prices_valid_round_trips
        ; Alcotest.test_case "corrupt_empty" `Quick test_spot_prices_corrupt_json_returns_empty
        ; Alcotest.test_case "filters_non_positive" `Quick test_spot_prices_filters_non_positive
        ] )
    ]
