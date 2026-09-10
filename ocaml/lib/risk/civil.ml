(** Which civil day a decision belongs to — the OCaml twin of [sibyl.civil].

    A civil day is a function of an instant AND a calendar. A [Date.t] carries the
    result and discards the calendar, so a day derived in UTC and a day derived in
    New York compare equal while answering different questions.

    The kill switch derived its daily-loss day with [~zone:Time_float.Zone.utc],
    which rolls at 20:00 America/New_York in EDT and 19:00 in EST — the middle of
    every US evening slate the books trade. One Eastern day therefore carried two
    independent loss budgets.

    A basis is a RULE, not a zone. CME trade dates open at 17:00 CT on the previous
    calendar day, so a Sunday-evening instant is civil Sunday in Chicago and belongs
    to Monday's trade date. Both values carry the same zone; only the roll offset
    tells them apart. That is why [t] carries an offset alongside its zone, and why
    a design that modelled a basis as a timezone would report a live CME producer as
    quiet.

    Kept deliberately small: this is what the risk layer needs, not a port of the
    whole Python module. [DayCount] and the business-day arithmetic have no OCaml
    consumer and are not duplicated here. *)

open! Core

type t =
  | Kalshi_et (** Kalshi contracts, US sports, US option expiries *)
  | Nyse_session (** an NYSE trading session *)
  | Cme_trade_date (** opens 17:00 CT the PREVIOUS calendar day *)
  | Venue_utc (** a venue that publishes on UTC *)
  | Internal_utc (** an internal accounting window, declared as a choice *)
[@@deriving sexp, equal, compare]

let name = function
  | Kalshi_et -> "KALSHI_ET"
  | Nyse_session -> "NYSE_SESSION"
  | Cme_trade_date -> "CME_TRADE_DATE"
  | Venue_utc -> "VENUE_UTC"
  | Internal_utc -> "INTERNAL_UTC"
;;

let of_name = function
  | "KALSHI_ET" -> Some Kalshi_et
  | "NYSE_SESSION" -> Some Nyse_session
  | "CME_TRADE_DATE" -> Some Cme_trade_date
  | "VENUE_UTC" -> Some Venue_utc
  | "INTERNAL_UTC" -> Some Internal_utc
  | _ -> None
;;

(** [of_name], but raising rather than returning [None].

    For a declared basis that must resolve -- a config key, say. A book whose
    basis fails to parse must not start: falling back to a default would put it
    on the wrong calendar and say nothing, and a book silently running the wrong
    daily-loss day is exactly what this module exists to prevent. *)
let of_name_exn s =
  match of_name s with
  | Some b -> b
  | None ->
    failwithf
      "unknown civil-day basis %S -- expected one of KALSHI_ET, NYSE_SESSION, \
       CME_TRADE_DATE, VENUE_UTC, INTERNAL_UTC"
      s
      ()
;;

(** The basis a book's config DECLARES ([risk.day_basis]), resolved for the one
    call that seats its kill switch on a calendar.

    This lives in the library rather than in [bin/main.ml] so that a test can
    call it. Panel round 2 (Kimi re-run): with the resolution inlined in the
    executable, the only pin on it was a substring grep of the source text, and
    a one-line shadow binding after the real one -- [let basis = Internal_utc in]
    -- kept every substring present and seated every dx book on UTC with 1,535
    tests green. A function has a return value a test can assert on; a source
    file does not.

    An EMPTY declaration is a config that predates the field. Such a book still
    starts -- refusing would break every older config -- but on a calendar it did
    not choose, and it says so, once, on stderr: UTC rolls the daily-loss budget
    at 20:00 America/New_York, mid-session for any US venue. A non-empty name
    that does not resolve raises (via [of_name_exn]), so a typo stops the book at
    startup instead of quietly seating it on a default. A book running the wrong
    daily-loss day looks completely healthy. *)
let of_declared declared =
  if String.is_empty declared
  then (
    eprintf
      "kill_switch: this book declares no risk.day_basis, so its daily-loss \
       budget runs on UTC -- which rolls at 20:00 America/New_York, mid-session \
       for any US venue. Declare one of KALSHI_ET, NYSE_SESSION, \
       CME_TRADE_DATE, VENUE_UTC or INTERNAL_UTC in the [risk] section.\n";
    Internal_utc)
  else of_name_exn declared
;;

(* Loading a named zone needs core_unix; plain core returns a [`Use_Time_unix]
   sentinel rather than a function. Memoised because [of_string] reads the tz
   database from disk. *)
let et = lazy (Time_float_unix.Zone.of_string "America/New_York")
let ct = lazy (Time_float_unix.Zone.of_string "America/Chicago")

let zone = function
  | Kalshi_et | Nyse_session -> force et
  | Cme_trade_date -> force ct
  | Venue_utc | Internal_utc -> Time_float_unix.Zone.utc
;;

(* Hours from local midnight at which this basis's day begins. Zero for an ordinary
   civil day; negative for a session that opens the previous evening. *)
let day_start_hours = function
  | Cme_trade_date -> -7
  | Kalshi_et | Nyse_session | Venue_utc | Internal_utc -> 0
;;

(** The day [instant] belongs to under [basis]. *)
let civil_day basis instant =
  let shifted =
    match day_start_hours basis with
    | 0 -> instant
    | h -> Time_float_unix.add instant (Time_float_unix.Span.of_hr (Float.of_int (-h)))
  in
  Time_float_unix.to_date shifted ~zone:(zone basis)
;;

(** The day key the kill switch stores, TAGGED with the basis that produced it.

    The tag is load-bearing. Between 20:00 and 24:00 Eastern the string
    ["2026-09-08"] is a valid day under both the old UTC rule and the new Eastern
    one, and it means different days. An untagged key restored across that window
    would compare unequal to the new key, take the day-roll branch, and re-anchor
    the budget mid-slate — the deploy itself causing the defect it fixes. *)
(** ["2026-09-08@KALSHI_ET"] -> [Some (date, "KALSHI_ET")]; [None] if malformed.

    Checking the tag with [is_suffix] alone is not enough, and the gap is in the
    silencing direction: ["@KALSHI_ET"] and ["1xxx@KALSHI_ET"] both carry the
    right tag with no usable date. A caller that accepts one seats a key the next
    comparison reads as a day roll, and the reset script's date compare is
    lexicographic — ["1xxx"] sorts before ["2026-09-09"], so a corrupted
    checkpoint could clear a live halt. *)
let parse_day_key key =
  match String.rsplit2 key ~on:'@' with
  | None -> None
  | Some (day, basis_name) ->
    if String.is_empty basis_name
    then None
    else (
      match Date.of_string day with
      | d -> Some (d, basis_name)
      | exception _ -> None)
;;

let day_key basis instant =
  Printf.sprintf "%s@%s" (Date.to_string (civil_day basis instant)) (name basis)
;;
