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

(* Per-PROCESS salt: the low 48 bits of this process's start time, in hex.
   `order_seq` restarts at 0 on every engine restart, so `owner:seq` alone would
   re-mint ids Alpaca has already seen and rejects as duplicates. 48 bits of
   nanoseconds wraps every ~78 hours, so for two starts of the SAME engine to
   collide they would have to land on the same nanosecond within that window.
   Deliberately NOT a timestamp per order: `created_at` already carries the time,
   and a full ns field costs 19 of the characters budgeted below. *)
let process_salt =
  let ns = Time_ns.to_int_ns_since_epoch (Time_ns.now ()) in
  sprintf "%012x" (Int.bit_and ns 0xFFFF_FFFF_FFFF)

(* Alpaca's documented client_order_id cap is 48 in some API versions and 128 in
   others, so this is budgeted for 48: owner(<=20) + ':' + salt(12) + ':' +
   seq(<=10) = 44 worst case.

   The owner is bounded, NOT the finished id. Truncating the id would cut the
   salt and counter off the END — converting a length problem into a permanent
   duplicate-id rejection, which is strictly worse than the overrun it was meant
   to prevent. Bounding the owner instead can only degrade READABILITY of the
   tag; the salt and counter always survive, so the id stays unique.

   In practice this never fires: tests/unit/config/test_dx_owner_uniqueness.py
   holds every deployed `[strategy] name` to <= 20 characters (longest today is
   "earnings_straddle", 17). *)
let max_owner_len = 20

let mint_order_id ~(owner : string) : string =
  Int.incr order_seq;
  let owner =
    if String.length owner <= max_owner_len
    then owner
    else String.sub owner ~pos:0 ~len:max_owner_len
  in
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
