(** Best-effort sd_notify(3): send a state string to $NOTIFY_SOCKET as an
    AF_UNIX SOCK_DGRAM. No-op when NOTIFY_SOCKET is unset; never raises (this
    is liveness signalling for systemd Type=notify + WatchdogSec — it must
    never affect the trading loop). Linux abstract sockets ($NOTIFY_SOCKET
    starting with '@') use a leading NUL in the address, per sd_notify(3). *)

open! Core

let notify (state : string) : unit =
  match Sys.getenv "NOTIFY_SOCKET" with
  | None -> ()
  | Some raw ->
    (try
       let addr =
         if String.is_prefix raw ~prefix:"@"
         then "\000" ^ String.drop_prefix raw 1 (* abstract socket *)
         else raw
       in
       let fd =
         Core_unix.socket ~domain:Core_unix.PF_UNIX ~kind:Core_unix.SOCK_DGRAM ~protocol:0 ()
       in
       Exn.protect
         ~f:(fun () ->
           let bytes = Bytes.of_string state in
           ignore
             (Core_unix.sendto fd ~buf:bytes ~pos:0 ~len:(Bytes.length bytes) ~mode:[]
                ~addr:(Core_unix.ADDR_UNIX addr)
               : int))
         ~finally:(fun () -> try Core_unix.close fd with _ -> ())
     with
     | _ -> ())
