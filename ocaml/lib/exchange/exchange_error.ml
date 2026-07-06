(** Exchange error classification — tag string errors as retriable, fatal, or auth failures.

    Uses string prefixes since the EXCHANGE interface returns [(_, string) Result.t].
    Enables the trading loop to distinguish transient failures from terminal ones. *)

open! Core

type category = Retriable | Fatal | Auth_failed
[@@deriving sexp, compare, equal]

(** Classify Deribit RPC error code. *)
let classify_rpc_code code =
  if code = 13004 || code = 10028 then Retriable        (* rate limit *)
  else if code = -32600 || code = -32602 then Fatal      (* invalid request/params *)
  else if code = 13009 || code = 13010 then Auth_failed  (* not authenticated *)
  else if code >= 10000 && code < 11000 then Fatal       (* exchange-specific *)
  else Retriable  (* unknown → retriable *)

(** Classify error string by content. *)
let classify_string err =
  if String.is_substring err ~substring:"Timeout"
     || String.is_substring err ~substring:"Not connected"
     || String.is_substring err ~substring:"Write pipe closed"
  then Retriable
  else if String.is_substring err ~substring:"Not authenticated" then Auth_failed
  else Fatal

(** Tag error string with category prefix. *)
let tag category msg =
  let prefix = match category with
    | Retriable -> "[RETRIABLE]"
    | Fatal -> "[FATAL]"
    | Auth_failed -> "[AUTH_FAILED]"
  in
  sprintf "%s %s" prefix msg

(** Parse category from tagged error string. *)
let parse_tag err =
  if String.is_prefix err ~prefix:"[RETRIABLE]" then Some Retriable
  else if String.is_prefix err ~prefix:"[FATAL]" then Some Fatal
  else if String.is_prefix err ~prefix:"[AUTH_FAILED]" then Some Auth_failed
  else None

(** Check if error is retriable. *)
let is_retriable err =
  match parse_tag err with Some Retriable -> true | _ -> false

(** True iff the error denotes a broker "insufficient buying power"
    rejection — an EXPECTED per-order economic condition, NOT a system fault.
    Narrow, high-precision match: must not shadow genuine auth/other faults.

    Deliberately does NOT match on bare "funds" — the real Alpaca message is
    "insufficient options buying power" (note the word BETWEEN "insufficient"
    and "buying power"; this is why the two substrings are checked
    independently rather than as one contiguous phrase), but a bare "funds"
    disjunct over-matched unrelated faults like "margin call: insufficient
    funds available" or "insufficient permissions to access funds endpoint" —
    neither of those is the exempt condition and both must still
    [record_error]. *)
let is_insufficient_funds err =
  let e = String.lowercase err in
  String.is_substring e ~substring:"insufficient"
  && (String.is_substring e ~substring:"buying power"
      || String.is_substring e ~substring:"buying_power")
