(** Kill switch — Layer 1 of the risk hierarchy.

    Atomic emergency halt with automatic triggers:
    - Daily loss exceeding configured threshold
    - Drawdown from peak exceeding configured threshold
    - Consecutive API/exchange errors exceeding configured count

    Mirrors Sibyl's KillSwitch in src/sibyl/risk/kill_switch.py.

    Thread-safe via mutable fields (OCaml 5.x single-domain). *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

(** Configuration for auto-trigger thresholds. *)
type config =
  { max_daily_loss_pct : float      (** default 0.10 = 10% *)
  ; max_drawdown_pct : float        (** default 0.20 = 20% *)
  ; max_consecutive_errors : int    (** default 10 *)
  }
[@@deriving sexp]

(** Event recorded when the kill switch triggers. *)
type event =
  { reason : string
  ; trigger_value : float
  ; threshold : float
  ; equity_at_trigger_cents : int
  ; peak_equity_cents : int
  ; triggered_at : string  (** ISO 8601 *)
  }
[@@deriving yojson]

let default_config =
  { max_daily_loss_pct = 0.10
  ; max_drawdown_pct = 0.20
  ; max_consecutive_errors = 10
  }

type t =
  { mutable killed : bool
  ; mutable reason : string option
  ; mutable killed_at : Time_ns.t option
  (* auto-trigger tracking *)
  ; config : config
  ; mutable peak_equity_cents : int
  ; mutable current_equity_cents : int
  ; mutable day_start_equity_cents : int
  ; mutable current_day : string
        (** ["YYYY-MM-DD@BASIS"], e.g. ["2026-09-08@KALSHI_ET"]. The tag is part
            of the value: the same date under two bases is two different days,
            and a reader that treats this as a bare date will compare it wrong. *)
  ; basis : Civil.t
        (** which civil day this book's daily-loss budget runs on *)
  ; mutable consecutive_errors : int
  ; mutable events : event list           (** reverse-chronological *)
  }

(** Create a kill switch with equity tracking and auto-triggers. *)
let create ~initial_equity_cents ?(config = default_config) ?(basis = Civil.Internal_utc) () =
  let now = Time_float_unix.now () in
  let day_key = Civil.day_key basis now in
  { killed = false
  ; reason = None
  ; killed_at = None
  ; config
  ; peak_equity_cents = initial_equity_cents
  ; current_equity_cents = initial_equity_cents
  ; day_start_equity_cents = initial_equity_cents
  ; current_day = day_key
  ; basis
  ; consecutive_errors = 0
  ; events = []
  }

(** Backward-compatible simple constructor for test code. *)
let create_simple () = create ~initial_equity_cents:0 ()

(** Internal: record an event and trip the switch. *)
let trigger t ~reason ~trigger_value ~threshold =
  if t.killed then ()  (* already triggered, don't double-record *)
  else begin
    let now = Time_ns.now () in
    let ev =
      { reason
      ; trigger_value
      ; threshold
      ; equity_at_trigger_cents = t.current_equity_cents
      ; peak_equity_cents = t.peak_equity_cents
      ; triggered_at =
          Time_ns.to_string_iso8601_basic now ~zone:Time_float.Zone.utc
      }
    in
    t.killed <- true;
    t.reason <- Some reason;
    t.killed_at <- Some now;
    t.events <- ev :: t.events
  end

(** Trip the kill switch manually. All subsequent order checks will fail. *)
let trip t ~reason =
  trigger t ~reason ~trigger_value:0.0 ~threshold:0.0

(** Reset the kill switch (manual recovery). Preserves peak equity and events. *)
let reset t =
  t.killed <- false;
  t.reason <- None;
  t.killed_at <- None;
  t.consecutive_errors <- 0

(** Check if killed. Returns [Error reason] if tripped. *)
let check t =
  if t.killed
  then Error (Option.value t.reason ~default:"Kill switch tripped")
  else Ok ()

let is_killed t = t.killed
let reason t = t.reason

(** Update equity and check daily loss + drawdown.
    Returns [Some event] if triggered. *)
let update_equity t ~current_equity_cents =
  if t.killed then None  (* already triggered *)
  else if current_equity_cents <= 0 then
    (* A non-positive equity reading is a missing/failed balance fetch — every
       on_checkpoint caller defaults a fetch Error to total_equity_cents = 0 —
       NOT a real total loss. Ignore it entirely: running the daily-loss /
       drawdown checks on a fabricated 0 spuriously trips (current 0 vs a
       positive day_start = -100% daily loss, and peak vs 0 = 100% drawdown),
       and updating state on it would corrupt peak/day-start tracking. Return
       None without touching state; the next cycle with a real balance resumes. *)
    None
  else begin
    t.current_equity_cents <- current_equity_cents;
    (* Check new trading day *)
    let now = Time_float_unix.now () in
    let today = Civil.day_key t.basis now in
    if not (String.equal today t.current_day) then begin
      t.current_day <- today;
      t.day_start_equity_cents <- current_equity_cents
    end;
    (* Update peak *)
    if current_equity_cents > t.peak_equity_cents then
      t.peak_equity_cents <- current_equity_cents;
    (* Check daily loss *)
    let daily_pnl_pct =
      if t.day_start_equity_cents = 0 then 0.0
      else
        Float.of_int (current_equity_cents - t.day_start_equity_cents)
        /. Float.of_int t.day_start_equity_cents
    in
    if Float.(daily_pnl_pct <= Float.neg t.config.max_daily_loss_pct) then begin
      let reason = sprintf "daily loss %.2f%% exceeds %.2f%% limit"
        (Float.abs daily_pnl_pct *. 100.0)
        (t.config.max_daily_loss_pct *. 100.0)
      in
      trigger t ~reason
        ~trigger_value:(Float.abs daily_pnl_pct)
        ~threshold:t.config.max_daily_loss_pct;
      List.hd t.events
    end
    else begin
      (* Check drawdown from peak *)
      let drawdown_pct =
        if t.peak_equity_cents = 0 then 0.0
        else
          Float.of_int (t.peak_equity_cents - current_equity_cents)
          /. Float.of_int t.peak_equity_cents
      in
      if Float.(drawdown_pct >= t.config.max_drawdown_pct) then begin
        let reason = sprintf "drawdown %.2f%% exceeds %.2f%% limit"
          (drawdown_pct *. 100.0)
          (t.config.max_drawdown_pct *. 100.0)
        in
        trigger t ~reason
          ~trigger_value:drawdown_pct
          ~threshold:t.config.max_drawdown_pct;
        List.hd t.events
      end
      else None
    end
  end

(** Record an API/exchange error. Triggers after N consecutive.
    Returns [Some event] if triggered. *)
let record_error t =
  if t.killed then None
  else begin
    t.consecutive_errors <- t.consecutive_errors + 1;
    if t.consecutive_errors >= t.config.max_consecutive_errors then begin
      let reason = sprintf "%d consecutive errors" t.consecutive_errors in
      trigger t ~reason
        ~trigger_value:(Float.of_int t.consecutive_errors)
        ~threshold:(Float.of_int t.config.max_consecutive_errors);
      List.hd t.events
    end
    else None
  end

(** Record a success (resets error counter). *)
let record_success t =
  t.consecutive_errors <- 0

(** Reset daily counters for new trading day. *)
let new_trading_day t ~equity_cents =
  let equity = Option.value equity_cents ~default:t.current_equity_cents in
  let now = Time_float_unix.now () in
  let today = Civil.day_key t.basis now in
  t.current_day <- today;
  t.day_start_equity_cents <- equity

(** Status dict for diagnostics/display. *)
let status t =
  [ "killed", Bool.to_string t.killed
  ; "reason", Option.value t.reason ~default:"none"
  ; "peak_equity_cents", Int.to_string t.peak_equity_cents
  ; "current_equity_cents", Int.to_string t.current_equity_cents
  ; "day_start_equity_cents", Int.to_string t.day_start_equity_cents
  ; "current_day", t.current_day
  ; "consecutive_errors", Int.to_string t.consecutive_errors
  ; "events_count", Int.to_string (List.length t.events)
  ]

(** Serialize state for crash recovery. *)
let snapshot_state t : Yojson.Safe.t =
  `Assoc
    [ "killed", `Bool t.killed
    ; "reason", (match t.reason with Some r -> `String r | None -> `Null)
    ; "peak_equity_cents", `Int t.peak_equity_cents
    ; "current_equity_cents", `Int t.current_equity_cents
    ; "day_start_equity_cents", `Int t.day_start_equity_cents
    ; "current_day", `String t.current_day
    ; "consecutive_errors", `Int t.consecutive_errors
    ; "events", `List (List.map t.events ~f:yojson_of_event)
    ]

(** Adopt a checkpointed day key, or refuse it and decide what that means.

    Three outcomes, and the middle one is why this is not a one-liner. Kept
    deliberately identical to Python's [KillSwitch._restore_day]: the two halves
    of the risk ladder must not disagree about which day a restored book is on.

    A key on this book's basis is adopted verbatim; if its date is past, the next
    [update_equity] rolls and re-anchors, which is correct because a day really
    did pass.

    A key this book cannot interpret is DISCARDED, because adopting it would make
    the next comparison read a day roll and re-anchor the budget to current
    equity. Between 20:00 and 24:00 Eastern that is mid-slate: the deploy itself
    handing a losing book a fresh budget.

    But discarding it silently strands the day-start anchor. An untagged key is
    UTC-derived, so the event it describes falls on this book's day [D] or
    [D±1]; if [D] is two or more days behind today the anchor is unambiguously
    stale, and keeping it would measure a new day's budget against an old day's
    equity — a book that lost money before going down would return already at its
    limit. So a key that old gets a real roll. Inside the ±1 ambiguity we keep the
    anchor, which fails toward halting: the safe direction.

    A key on this basis dated AFTER today is the one shape "adopted verbatim"
    gets wrong. A forward-skewed host clock, a restored backup, a hand edit: the
    next [update_equity] compares its own key against the future one, reads a
    day roll, and re-anchors the budget inside the live session — the mid-slate
    re-anchor this mechanism exists to prevent. It is clamped to today's key with
    the anchor HELD, which fails toward halting. Python clamps the same way. *)
let restore_day t v =
  let now = Time_float_unix.now () in
  let today = Civil.civil_day t.basis now in
  match Civil.parse_day_key v with
  | Some (d, basis_name) when String.equal basis_name (Civil.name t.basis) ->
    if Date.( > ) d today
    then (
      t.current_day <- Civil.day_key t.basis now;
      eprintf
        "kill_switch: checkpoint day %S is on this book's basis (%s) but %d day(s) AHEAD \
         of today; adopting %S and HOLDING the restored day-start budget, because \
         adopting a future key makes the next equity update read a day roll and \
         re-anchor mid-session\n"
        v
        (Civil.name t.basis)
        (Date.diff d today)
        t.current_day)
    else t.current_day <- v
  | _ ->
    (* Parse the date part on its own, NOT via [parse_day_key]. An untagged key
       has no ['@'] at all, so a parser that requires the tag returns [None] for
       it — and the untagged key is the migration case this branch exists to
       handle. Requiring the tag makes the staleness test dead code for the only
       inputs that reach it in production. *)
    let day_part = Option.value_map (String.rsplit2 v ~on:'@') ~default:v ~f:fst in
    let stored_date = try Some (Date.of_string day_part) with _ -> None in
    (* [Date.diff today d] is signed on purpose: a stored date AHEAD of today is
       negative, not [>= 2], and falls through to the hold branch. *)
    (match stored_date with
     | Some d when Date.diff today d >= 2 ->
       t.current_day <- Printf.sprintf "%s@%s" (Date.to_string d) (Civil.name t.basis);
       eprintf
         "kill_switch: checkpoint day %S is not on this book's basis (%s) but is %d days \
          old; re-tagging it as %S so the ordinary day roll re-anchors the budget, \
          rather than measuring a new day against a stale anchor\n"
         v
         (Civil.name t.basis)
         (Date.diff today d)
         t.current_day
     | _ ->
       t.current_day <- Civil.day_key t.basis now;
       eprintf
         "kill_switch: checkpoint day %S is not on this book's basis (%s); adopting %S \
          and HOLDING the restored day-start budget, because this may still be the same \
          session the key was written in\n"
         v
         (Civil.name t.basis)
         t.current_day)
;;

(** Restore state from checkpoint. Silently ignores missing keys. *)
let restore_state t (json : Yojson.Safe.t) =
  match json with
  | `Assoc fields ->
    let get_bool key =
      match List.Assoc.find fields ~equal:String.equal key with
      | Some (`Bool b) -> Some b | _ -> None
    in
    let get_string key =
      match List.Assoc.find fields ~equal:String.equal key with
      | Some (`String s) -> Some s | _ -> None
    in
    let get_int key =
      match List.Assoc.find fields ~equal:String.equal key with
      | Some (`Int i) -> Some i | _ -> None
    in
    Option.iter (get_bool "killed") ~f:(fun v ->
      t.killed <- v;
      if v then t.killed_at <- Some (Time_ns.now ()));
    (match List.Assoc.find fields ~equal:String.equal "reason" with
     | Some (`String s) -> t.reason <- Some s
     | Some `Null -> t.reason <- None
     | _ -> ());
    Option.iter (get_int "peak_equity_cents") ~f:(fun v ->
      t.peak_equity_cents <- v);
    Option.iter (get_int "current_equity_cents") ~f:(fun v ->
      t.current_equity_cents <- v);
    Option.iter (get_int "day_start_equity_cents") ~f:(fun v ->
      t.day_start_equity_cents <- v);
    (* A day key is only meaningful alongside the basis that produced it, so a
       key this book cannot interpret is DISCARDED rather than adopted.

       Two shapes arrive here: a bare "2026-09-08" written before day keys were
       tagged, and a key tagged with a basis this book no longer runs on. Adopt
       either and the next [update_equity] compares its own freshly-tagged key
       against the stale one, finds them different, takes the new-trading-day
       branch, and re-anchors [day_start_equity_cents] to the current balance.
       Between 20:00 and 24:00 Eastern that lands mid-slate, so the deploy would
       silently cause the defect it ships to fix.

       Everything else in the checkpoint is still restored: this governs which
       day we think it is, not whether the switch is tripped. *)
    Option.iter (get_string "current_day") ~f:(fun v -> restore_day t v);
    Option.iter (get_int "consecutive_errors") ~f:(fun v ->
      t.consecutive_errors <- v);
    (match List.Assoc.find fields ~equal:String.equal "events" with
     | Some (`List evts) ->
       t.events <- List.filter_map evts ~f:(fun j ->
         try Some (event_of_yojson j) with _ -> None)
     | _ -> ())
  | _ -> ()  (* non-object JSON: silently ignore *)
