(** Best-effort sd_notify(3) client for systemd Type=notify + WatchdogSec
    liveness signalling. See sd_notify.ml for details. *)

(** [notify state] sends [state] (e.g. ["READY=1"], ["WATCHDOG=1"]) to the
    unix datagram socket named by $NOTIFY_SOCKET. No-op if the env var is
    unset. Never raises — a send failure (malformed path, no listener, etc.)
    is swallowed, since this is diagnostic liveness signalling and must never
    affect the trading loop. *)
val notify : string -> unit
