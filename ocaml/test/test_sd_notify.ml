(** Tests for the best-effort sd_notify(3) helper (systemd watchdog liveness
    signalling). *)

open! Core

(* ── Helpers ─────────────────────────────────── *)

let tmp_socket_dir () = Core_unix.mkdtemp "/tmp/sibyl_dx_test_sd_notify_"

(* Bind a receiving SOCK_DGRAM unix socket at [path], returning the fd. *)
let bind_receiver path =
  let fd = Core_unix.socket ~domain:Core_unix.PF_UNIX ~kind:Core_unix.SOCK_DGRAM ~protocol:0 () in
  Core_unix.bind fd ~addr:(Core_unix.ADDR_UNIX path);
  fd

let recv_string fd =
  let buf = Bytes.create 256 in
  let len, _addr = Core_unix.recvfrom fd ~buf ~pos:0 ~len:(Bytes.length buf) ~mode:[] in
  Bytes.To_string.sub buf ~pos:0 ~len

(* ── Test 1: NOTIFY_SOCKET unset → no-op, no raise ───────────── *)

let test_unset_is_noop () =
  Core_unix.unsetenv "NOTIFY_SOCKET";
  (* Would raise on failure; alcotest treats an uncaught exn as a failure. *)
  Sibyl_ipc.Sd_notify.notify "READY=1"

(* ── Test 2: bound socket receives the exact bytes ───────────── *)

let test_delivers_bytes () =
  let dir = tmp_socket_dir () in
  let sock_path = dir ^/ "notify.sock" in
  let receiver = bind_receiver sock_path in
  Exn.protect
    ~f:(fun () ->
      Core_unix.putenv ~key:"NOTIFY_SOCKET" ~data:sock_path;
      Sibyl_ipc.Sd_notify.notify "WATCHDOG=1";
      let received = recv_string receiver in
      Alcotest.(check string) "watchdog bytes" "WATCHDOG=1" received)
    ~finally:(fun () ->
      Core_unix.unsetenv "NOTIFY_SOCKET";
      (try Core_unix.close receiver with _ -> ());
      (try Core_unix.unlink sock_path with _ -> ()))

(* ── Test 3: malformed / nonexistent socket path → still no-op ── *)

let test_malformed_path_is_noop () =
  Exn.protect
    ~f:(fun () ->
      Core_unix.putenv ~key:"NOTIFY_SOCKET" ~data:"/nonexistent-dir-xyz/does/not/exist.sock";
      (* Would raise on failure; the point is this returns () regardless. *)
      Sibyl_ipc.Sd_notify.notify "READY=1")
    ~finally:(fun () -> Core_unix.unsetenv "NOTIFY_SOCKET")

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "sd_notify"
    [ ( "notify"
      , [ Alcotest.test_case "unset_is_noop" `Quick test_unset_is_noop
        ; Alcotest.test_case "delivers_bytes" `Quick test_delivers_bytes
        ; Alcotest.test_case "malformed_path_is_noop" `Quick test_malformed_path_is_noop
        ] )
    ]
