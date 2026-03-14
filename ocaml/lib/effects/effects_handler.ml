(** Functor-based effect handler system for sibyl-dx.

    Provides composable abstractions for intercepting side effects
    (logging, price fetching, risk checks) in the trading pipeline.
    Uses functors and records rather than OCaml 5 algebraic effects
    for broad compatibility and explicitness. *)

open! Core

(* ── Effect type signatures ────────────────────────────────────── *)

(** An effect describes a side-effectful operation with a request
    type and a response type. *)
module type EFFECT = sig
  type request
  type response
  val name : string
end

(** A handler interprets effects within a context. *)
module type HANDLER = sig
  type request
  type response
  type context
  val handle : context -> request -> response
end

(* ── Concrete effects ──────────────────────────────────────────── *)

(** Logging effect — records a message string, returns unit. *)
module LogEffect = struct
  type request = string
  type response = unit
  let name = "log"
end

(** Price fetch effect — retrieves price for a symbol. *)
module PriceEffect = struct
  type request = string
  type response = float
  let name = "price"
end

(** Risk check effect — validates a proposed trade. *)
module RiskEffect = struct
  type check_params =
    { symbol : string
    ; size : float
    ; price : float
    }

  type request = check_params
  type response = bool
  let name = "risk"

  let check ~symbol ~size ~price =
    { symbol; size; price }
end

(* ── Handler functor ───────────────────────────────────────────── *)

(** [MakeHandler] builds a handler module from an effect and a context
    type paired with an interpretation function. *)
module MakeHandler
    (E : EFFECT)
    (Ctx : sig
       type t
       val interpret : t -> E.request -> E.response
     end) : HANDLER
  with type request = E.request
   and type response = E.response
   and type context = Ctx.t =
struct
  type request = E.request
  type response = E.response
  type context = Ctx.t
  let handle ctx req = Ctx.interpret ctx req
end

(* ── Retry combinator ──────────────────────────────────────────── *)

module Retry = struct
  (** Try [f] up to [max_attempts] times. Returns [Ok v] on the first
      success or [Error msg] if every attempt fails. *)
  let with_retry ~max_attempts (f : unit -> ('a, string) result) =
    let last_err = ref "no attempts made" in
    let result = ref None in
    let attempt = ref 0 in
    while !attempt < max_attempts && Option.is_none !result do
      Int.incr attempt;
      match f () with
      | Ok v -> result := Some v
      | Error e -> last_err := e
    done;
    match !result with
    | Some v -> Ok v
    | None ->
      Error
        (sprintf "failed after %d attempts: %s" max_attempts !last_err)
end

(* ── Dry-run handler ───────────────────────────────────────────── *)

module DryRun = struct
  type log_entry =
    { timestamp : float
    ; action : string
    ; details : string
    }

  type t =
    { mutable entries : log_entry list
    }

  let create () = { entries = [] }

  let record t action details =
    let entry =
      { timestamp = Core_unix.gettimeofday ()
      ; action
      ; details
      }
    in
    t.entries <- entry :: t.entries

  let entries t = List.rev t.entries

  (** Run a function with a fresh dry-run context, collecting all
      recorded side effects without executing them. Returns the
      collected entries and the function result. *)
  let run f =
    let ctx = create () in
    let result = f ctx in
    (entries ctx, result)
end

(* ── Handler composition ───────────────────────────────────────── *)

module Compose = struct
  (** Left-to-right function composition: [pipe f g x = g (f x)]. *)
  let pipe f g x = g (f x)

  (** Compose a list of handlers (endomorphisms) into a single handler.
      An empty list yields the identity function. *)
  let compose_handlers handlers =
    List.fold_left handlers ~init:Fn.id ~f:pipe
end

(* ── Built-in handler instances ────────────────────────────────── *)

(** A log handler backed by DryRun — records log messages instead of
    printing them. *)
module DryRunLogHandler = MakeHandler (LogEffect) (struct
  type t = DryRun.t
  let interpret ctx msg = DryRun.record ctx "log" msg
end)

(** A price handler backed by a static lookup table.
    Returns 0.0 for unknown symbols. *)
module StaticPriceHandler = MakeHandler (PriceEffect) (struct
  type t = (string * float) list

  let interpret prices symbol =
    List.Assoc.find prices ~equal:String.equal symbol
    |> Option.value ~default:0.0
end)

type risk_limit_config = { max_size : float }

(** A risk handler with configurable max-size limit.
    Rejects trades where size exceeds max_size or price <= 0. *)
module SimpleLimitRiskHandler = MakeHandler (RiskEffect) (struct
  type t = risk_limit_config

  let interpret ctx (p : RiskEffect.check_params) =
    Float.( <= ) p.size ctx.max_size
    && Float.( > ) p.price 0.0
end)

(* ── Pipeline combinator ───────────────────────────────────────── *)

(** A step in a processing pipeline that can log via DryRun and
    transform a value. *)
type 'a pipeline_step =
  { step_name : string
  ; run : DryRun.t -> 'a -> 'a
  }

(** Build and run a multi-step pipeline, collecting all dry-run
    entries along the way. *)
let run_pipeline steps initial =
  let ctx = DryRun.create () in
  let result =
    List.fold_left steps ~init:initial ~f:(fun acc step ->
      DryRun.record ctx "pipeline" (sprintf "entering %s" step.step_name);
      step.run ctx acc)
  in
  (DryRun.entries ctx, result)
