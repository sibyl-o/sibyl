(** Tests for position checkpoint JSON persistence. *)

open! Core
open! Async
open Sibyl_contract.Instrument

let run_async f = Thread_safe.block_on_async_exn f

let tmp_dir = "/tmp/sibyl_dx_test_ckpt"

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let setup () =
  Core_unix.mkdir_p tmp_dir

let test_path () =
  sprintf "%s/test_ckpt_%d.json" tmp_dir (Random.int 100000)

(* ── Save / Load roundtrip ─────────────────── *)

let test_save_load_roundtrip () =
  setup ();
  let path = test_path () in
  let ckpt : Sibyl_trading.Checkpoint.t =
    { positions =
        [ { instrument = btc_perp
          ; quantity = 3
          ; avg_price_cents = 9500_00
          ; unrealized_pnl_cents = 100_00
          } ]
    ; available_cents = 9000_00
    ; total_equity_cents = 10_000_00
    ; cycle_count = 42
    ; total_orders = 7
    ; saved_at = "2026-02-26T12:00:00Z"
    ; kill_switch_state = None
    ; slippage_state = None
    ; order_tracker_state = None
    ; pnl_tracker_state = None
    ; greeks_snapshot = None
    }
  in
  (match Sibyl_trading.Checkpoint.save ckpt ~path with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_trading.Checkpoint.load ~path with
  | Error e -> Alcotest.fail e
  | Ok None -> Alcotest.fail "expected Some"
  | Ok (Some loaded) ->
    Alcotest.(check int) "cycle" 42 loaded.cycle_count;
    Alcotest.(check int) "orders" 7 loaded.total_orders;
    Alcotest.(check int) "available" 9000_00 loaded.available_cents;
    Alcotest.(check int) "equity" 10_000_00 loaded.total_equity_cents;
    Alcotest.(check int) "positions" 1 (List.length loaded.positions);
    let pos = List.hd_exn loaded.positions in
    Alcotest.(check int) "qty" 3 pos.quantity;
    Alcotest.(check int) "avg_price" 9500_00 pos.avg_price_cents

(* ── Missing file → None ───────────────────── *)

let test_missing_file () =
  let path = "/tmp/nonexistent_ckpt_99999.json" in
  match Sibyl_trading.Checkpoint.load ~path with
  | Ok None -> ()  (* expected *)
  | Ok (Some _) -> Alcotest.fail "should be None"
  | Error e -> Alcotest.fail e

(* ── Corrupt JSON → Error ──────────────────── *)

let test_corrupt_json () =
  setup ();
  let path = test_path () in
  Out_channel.write_all path ~data:"{ not valid json !!!";
  match Sibyl_trading.Checkpoint.load ~path with
  | Error _ -> ()  (* expected *)
  | Ok _ -> Alcotest.fail "should be Error for corrupt JSON"

(* ── Atomic write ──────────────────────────── *)

let test_atomic_write () =
  setup ();
  let path = test_path () in
  let ckpt : Sibyl_trading.Checkpoint.t =
    { positions = []; available_cents = 500_00
    ; total_equity_cents = 500_00; cycle_count = 1
    ; total_orders = 0; saved_at = "2026-01-01T00:00:00Z"
    ; kill_switch_state = None; slippage_state = None; order_tracker_state = None
    ; pnl_tracker_state = None; greeks_snapshot = None }
  in
  (* Save should not leave .tmp file behind *)
  (match Sibyl_trading.Checkpoint.save ckpt ~path with
   | Ok () ->
     Alcotest.(check bool) "file exists" true (Sys_unix.file_exists_exn path);
     Alcotest.(check bool) "no tmp" false
       (Sys_unix.file_exists_exn (path ^ ".tmp"))
   | Error e -> Alcotest.fail e)

(* ── from_paper_state ──────────────────────── *)

let test_from_paper_state () =
  let positions : position list =
    [ { instrument = btc_perp; quantity = 2
      ; avg_price_cents = 9500_00; unrealized_pnl_cents = 50_00 } ]
  in
  let balance : balance =
    { available_cents = 8000_00; total_equity_cents = 10_000_00
    ; margin_used_cents = 2000_00; currency = USD }
  in
  let ckpt = Sibyl_trading.Checkpoint.from_paper_state
    ~positions ~balance ~cycle_count:10 ~total_orders:5 () in
  Alcotest.(check int) "cycle" 10 ckpt.cycle_count;
  Alcotest.(check int) "orders" 5 ckpt.total_orders;
  Alcotest.(check int) "available" 8000_00 ckpt.available_cents;
  Alcotest.(check int) "1 position" 1 (List.length ckpt.positions)

(* ── restore_to_paper ──────────────────────── *)

let test_restore_to_paper () =
  run_async (fun () ->
    let%bind result = Sibyl_exchange.Paper.connect () in
    let conn = Result.ok_exn result in
    let ckpt : Sibyl_trading.Checkpoint.t =
      { positions =
          [ { instrument = btc_perp; quantity = 5
            ; avg_price_cents = 9600_00; unrealized_pnl_cents = 0 } ]
      ; available_cents = 7500_00
      ; total_equity_cents = 9500_00
      ; cycle_count = 20
      ; total_orders = 8
      ; saved_at = "2026-02-26T00:00:00Z"
      ; kill_switch_state = None
      ; slippage_state = None
      ; order_tracker_state = None
      ; pnl_tracker_state = None
      ; greeks_snapshot = None
      }
    in
    Sibyl_trading.Checkpoint.restore_to_paper conn ckpt;
    (* Check balance restored *)
    let%bind bal = Sibyl_exchange.Paper.get_balance conn in
    (match bal with
     | Ok b ->
       Alcotest.(check int) "balance" 7500_00 b.available_cents;
       Alcotest.(check int) "equity" 9500_00 b.total_equity_cents
     | Error e -> Alcotest.fail e);
    (* Check positions restored *)
    let%bind pos = Sibyl_exchange.Paper.get_positions conn in
    (match pos with
     | Ok positions ->
       Alcotest.(check int) "1 position" 1 (List.length positions);
       let p = List.hd_exn positions in
       Alcotest.(check int) "qty 5" 5 p.quantity;
       Alcotest.(check int) "avg price" 9600_00 p.avg_price_cents
     | Error e -> Alcotest.fail e);
    return ())

(* ── Multiple positions roundtrip ──────────── *)

let test_multiple_positions () =
  setup ();
  let path = test_path () in
  let eth_perp = Future
    { underlying = "ETH"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit } in
  let ckpt : Sibyl_trading.Checkpoint.t =
    { positions =
        [ { instrument = btc_perp; quantity = 2
          ; avg_price_cents = 9500_00; unrealized_pnl_cents = 0 }
        ; { instrument = eth_perp; quantity = -1
          ; avg_price_cents = 3500_00; unrealized_pnl_cents = -50_00 }
        ]
    ; available_cents = 8000_00; total_equity_cents = 10_000_00
    ; cycle_count = 5; total_orders = 3
    ; saved_at = "2026-02-26T12:00:00Z"
    ; kill_switch_state = None
    ; slippage_state = None
    ; order_tracker_state = None
    ; pnl_tracker_state = None
    ; greeks_snapshot = None
    }
  in
  (match Sibyl_trading.Checkpoint.save ckpt ~path with
   | Ok () -> ()
   | Error e -> Alcotest.fail e);
  match Sibyl_trading.Checkpoint.load ~path with
  | Ok (Some loaded) ->
    Alcotest.(check int) "2 positions" 2 (List.length loaded.positions)
  | _ -> Alcotest.fail "roundtrip failed"

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "checkpoint"
    [ ( "roundtrip"
      , [ Alcotest.test_case "save_load" `Quick test_save_load_roundtrip
        ; Alcotest.test_case "multiple_positions" `Quick test_multiple_positions
        ] )
    ; ( "edge_cases"
      , [ Alcotest.test_case "missing_file" `Quick test_missing_file
        ; Alcotest.test_case "corrupt_json" `Quick test_corrupt_json
        ; Alcotest.test_case "atomic_write" `Quick test_atomic_write
        ] )
    ; ( "paper_integration"
      , [ Alcotest.test_case "from_state" `Quick test_from_paper_state
        ; Alcotest.test_case "restore" `Quick test_restore_to_paper
        ] )
    ]
