open! Core
open Sibyl_contract.Instrument

(* Stage markers — uninhabited phantom types. Their only role is to index
   [t]; they carry no runtime representation. *)
type unchecked
type 'a greeks_checked
type 'a poslimit_checked
type 'a vpin_scaled
type 'a dq_checked
type 'a funding_checked
type 'a liq_checked
type 'a cvar_checked

(* The phantom parameter ['stage] does not appear in the fields, so a record
   built with [recast] inhabits any stage the surrounding type annotation
   demands. [recast] is private to this module (absent from the .mli), so
   external code cannot use it to skip a stage. *)
type 'stage t =
  { signal : Strategy_intf.signal
  ; quantity : int
  ; scale : float
  }

let recast (o : _ t) : _ t =
  { signal = o.signal; quantity = o.quantity; scale = o.scale }

let of_signal (signal : Strategy_intf.signal) ~base_scale : unchecked t =
  { signal; quantity = signal.quantity; scale = base_scale }

let greeks (o : 'a t) (portfolio_greeks : Sibyl_contract.Greeks.t)
    (limits : Sibyl_risk.Greeks_risk.limits) : ('a greeks_checked t, string) result =
  match Sibyl_risk.Greeks_risk.check_greeks portfolio_greeks limits with
  | [] -> Ok (recast o)
  | violations ->
    let detail =
      String.concat ~sep:", "
        (List.map violations ~f:(fun v ->
           Sexp.to_string_hum (Sibyl_risk.Greeks_risk.sexp_of_violation v)))
    in
    Error (sprintf "risk violation for %s: %s" o.signal.reason detail)

let position_limits (o : 'a greeks_checked t)
    (result : Sibyl_risk.Position_limits.check_result option)
    : ('a poslimit_checked t, string) result =
  match result with
  | None -> Ok (recast o)
  | Some r ->
    if r.approved then Ok { (recast o) with quantity = r.allowed_quantity }
    else Error (sprintf "position limit (%s): %s" r.layer r.reason)

let scale_vpin (o : 'a poslimit_checked t) ~scale : 'a vpin_scaled t =
  let quantity =
    if Float.( < ) scale 1.0
    then Int.max 1 (Float.to_int (Float.round_nearest (Float.of_int o.quantity *. scale)))
    else o.quantity
  in
  { (recast o) with quantity }

let data_quality (o : 'a vpin_scaled t)
    (gate : Sibyl_risk.Data_quality_gate.t option)
    ~(orderbook : orderbook option) : ('a dq_checked t, string) result =
  match gate with
  | None -> Ok (recast o)
  | Some dq ->
    (match orderbook with
     (* No orderbook for this instrument: legacy passed at scale 1.0. *)
     | None -> Ok (recast o)
     | Some ob ->
       (* signal_age_s / confidence are fixed at the legacy call-site values. *)
       let r =
         Sibyl_risk.Data_quality_gate.check dq ~orderbook:ob ~signal_age_s:0.0 ~confidence:1.0
       in
       if r.approved then Ok { (recast o) with scale = o.scale *. r.scale }
       else Error (sprintf "data_quality: %s" r.reason))

type gate_mode =
  | Observe
  | Enforce

type funding_check =
  { net_edge_cents : int
  ; edge_hurdle_cents : int
  }

type liq_check =
  { liq_distance_pct : float
  ; min_buffer_pct : float
  }

let funding_cost (o : 'a dq_checked t) (mode : gate_mode) (check : funding_check option)
    : ('a funding_checked t, string) result =
  match check with
  | None -> Ok (recast o)
  | Some c ->
    if c.net_edge_cents <= c.edge_hurdle_cents
    then (
      match mode with
      | Observe -> Ok (recast o)
      | Enforce ->
        Error
          (sprintf "funding_cost: net edge %dc <= hurdle %dc (%s)" c.net_edge_cents
             c.edge_hurdle_cents o.signal.reason))
    else Ok (recast o)

let liq_distance (o : 'a funding_checked t) (mode : gate_mode) (check : liq_check option)
    : ('a liq_checked t, string) result =
  match check with
  | None -> Ok (recast o)
  | Some c ->
    if Float.(c.liq_distance_pct < c.min_buffer_pct)
    then (
      match mode with
      | Observe -> Ok (recast o)
      | Enforce ->
        Error
          (sprintf "liq_distance: %.3f < buffer %.3f (%s)" c.liq_distance_pct c.min_buffer_pct
             o.signal.reason))
    else Ok (recast o)

let cvar (o : 'a liq_checked t) (gate : Sibyl_risk.Cvar_gate.t option)
    : ('a cvar_checked t, string) result =
  match gate with
  | None -> Ok (recast o)
  | Some cg ->
    let r = Sibyl_risk.Cvar_gate.check cg in
    if r.approved then Ok { (recast o) with scale = o.scale *. r.scale }
    else Error (sprintf "cvar: %s" r.reason)

let final_quantity (o : _ cvar_checked t) : int =
  Int.max 1 (Float.to_int (Float.round_nearest (Float.of_int o.quantity *. o.scale)))

(* Monotonic per-process counter. Async is single-threaded here, so a plain ref
   is sufficient. *)
let order_seq = ref 0

(* Per-PROCESS salt: this process's start time XOR its pid, low 48 bits, in hex.
   `order_seq` restarts at 0 on every engine restart, so `owner:seq` alone would
   re-mint ids the venue has already seen and rejects as duplicates.

   The pid is what makes SAME-BOOT starts safe. The nine engines are started by
   one systemd transaction, so their start times can land within the same clock
   tick on a coarse clocksource; time alone would then hand two of them the same
   salt. The kernel guarantees live pids are distinct, so XORing it in makes a
   same-tick collision impossible rather than merely improbable. The time half
   still separates restarts of the same pid.

   Precisely: the salt is (start_ns XOR pid) mod 2^48, so two starts collide only
   if their mixed values are congruent mod 2^48 (~3.3 days of ns) — NOT merely if
   they share a nanosecond.

   Deliberately NOT a timestamp per order: `created_at` already carries the time,
   and a full ns field would cost 19 of the characters budgeted below. *)
let process_salt =
  let ns = Time_ns.to_int_ns_since_epoch (Time_ns.now ()) in
  let pid = Pid.to_int (Core_unix.getpid ()) in
  sprintf "%012x" (Int.bit_and (Int.bit_xor ns pid) 0xFFFF_FFFF_FFFF)

(* Alpaca's documented client_order_id cap is 48 in some API versions and 128 in
   others, so this is budgeted for 48: owner(<=20) + ':' + salt(12) + ':' + seq
   = 44 at ten digits of seq.

   A bad owner is never TRUNCATED. An earlier version truncated it and claimed
   that could "only degrade readability" because the salt and counter still made
   the id unique. That argument is WRONG: the tag exists so a position can be
   attributed back to a strategy, and attribution reads the field BEFORE the
   first ':'. Two owners sharing a 20-char prefix would truncate to the same tag
   and have their positions silently merged — precisely the failure this whole
   mechanism exists to prevent. Unique ids are not the goal; unique OWNERS are.
   A ':' in the owner is equally unusable: it would make the tag parse into the
   wrong field.

   But this function is TOTAL — it does not raise. Validation belongs at boot
   (see {!validate_owner}), not on the hot path, because `mint_order_id` is
   reached from `flatten_positions` during `graceful_shutdown`. A raise there
   would abort the flatten mid-way and leave the venue holding the positions:
   that trades a silent attribution merge for a refusal to CLOSE, which is
   strictly worse and is the same guard-versus-actuator asymmetry as #1559.

   So a bad owner degrades to the `invalid` sentinel instead. The id stays
   globally unique (salt + seq are untouched), the flatten completes, and the tag
   says `invalid` rather than falsely claiming a real strategy — an honest
   "unknown", never a wrong attribution.

   In deployment this is unreachable: {!validate_owner} runs at startup and
   tests/unit/config/test_dx_owner_uniqueness.py holds every deployed
   `[strategy] name` to `^[a-z0-9_]{1,20}$` (longest today is
   "earnings_straddle", 17). Reaching the sentinel means a caller passed a
   non-config owner — a programming error, which `validate_owner` makes loud at
   the only moment it is safe to be loud. *)
let max_owner_len = 20

(* Deliberately NOT a plausible strategy name, and it cannot round-trip into one:
   attribution reading the field before the first ':' gets a value that is
   obviously not an arm. *)
let invalid_owner_sentinel = "invalid"

let owner_problem (owner : string) : string option =
  if String.is_empty owner
  then Some "must not be empty"
  else if String.length owner > max_owner_len
  then Some (sprintf "is %d bytes, over the %d-byte budget" (String.length owner) max_owner_len)
  else if String.contains owner ':'
  then Some "must not contain ':' (it would parse into the wrong tag field)"
  else if String.equal owner invalid_owner_sentinel
  then
    (* Reserved: a strategy actually NAMED "invalid" would be indistinguishable
       from a degraded mint in the attribution stream, and the sentinel's whole
       value is that it can only mean "owner failed validation". mint_order_id
       stays total under this rule — the degrade path maps "invalid" to
       "invalid", the same string, so no new behavior on the flatten path. *)
    Some "is reserved (it is the degraded-mint sentinel)"
  else None

(** Raise if [owner] cannot be used as an ownership tag.

    Call this at STARTUP, once per engine, before any order can be placed. It is
    the loud half of the contract; {!mint_order_id} is deliberately the quiet
    half, because the quiet half runs on the shutdown-flatten path. *)
let validate_owner ~(owner : string) : unit =
  match owner_problem owner with
  | None -> ()
  | Some problem -> invalid_argf "owner %S %s" owner problem ()

let mint_order_id ~(owner : string) : string =
  Int.incr order_seq;
  let owner = if Option.is_some (owner_problem owner) then invalid_owner_sentinel else owner in
  sprintf "%s:%s:%d" owner process_salt !order_seq

let to_order ~(owner : string) (o : _ cvar_checked t) : order =
  { id = mint_order_id ~owner
  ; instrument = o.signal.instrument
  ; side = o.signal.side
  ; price_cents = o.signal.price_cents
  ; quantity = final_quantity o
  ; filled_quantity = 0
  ; status = Pending
  ; created_at = Time_ns.now ()
  }
