(** Functor-based effect handler system for sibyl-dx.

    Provides composable abstractions for intercepting side effects
    (logging, price fetching, risk checks) in the trading pipeline. *)

(** {1 Effect and handler signatures} *)

module type EFFECT = sig
  type request
  type response
  val name : string
end

module type HANDLER = sig
  type request
  type response
  type context
  val handle : context -> request -> response
end

(** {1 Concrete effects} *)

module LogEffect : sig
  type request = string
  type response = unit
  val name : string
end

module PriceEffect : sig
  type request = string
  type response = float
  val name : string
end

module RiskEffect : sig
  type check_params =
    { symbol : string
    ; size : float
    ; price : float
    }

  type request = check_params
  type response = bool
  val name : string
  val check : symbol:string -> size:float -> price:float -> check_params
end

(** {1 Handler functor} *)

module MakeHandler
    (E : EFFECT)
    (Ctx : sig
       type t
       val interpret : t -> E.request -> E.response
     end) : HANDLER
  with type request = E.request
   and type response = E.response
   and type context = Ctx.t

(** {1 Retry combinator} *)

module Retry : sig
  val with_retry
    :  max_attempts:int
    -> (unit -> ('a, string) result)
    -> ('a, string) result
end

(** {1 Dry-run handler} *)

module DryRun : sig
  type log_entry =
    { timestamp : float
    ; action : string
    ; details : string
    }

  type t

  val create : unit -> t
  val record : t -> string -> string -> unit
  val entries : t -> log_entry list

  val run : (t -> 'a) -> log_entry list * 'a
end

(** {1 Handler composition} *)

module Compose : sig
  val pipe : ('a -> 'b) -> ('b -> 'c) -> 'a -> 'c
  val compose_handlers : ('a -> 'a) list -> 'a -> 'a
end

(** {1 Built-in handler instances} *)

module DryRunLogHandler :
  HANDLER
    with type request = LogEffect.request
     and type response = LogEffect.response
     and type context = DryRun.t

module StaticPriceHandler :
  HANDLER
    with type request = PriceEffect.request
     and type response = PriceEffect.response
     and type context = (string * float) list

type risk_limit_config = { max_size : float }

module SimpleLimitRiskHandler :
  HANDLER
    with type request = RiskEffect.request
     and type response = RiskEffect.response
     and type context = risk_limit_config

(** {1 Pipeline combinator} *)

type 'a pipeline_step =
  { step_name : string
  ; run : DryRun.t -> 'a -> 'a
  }

val run_pipeline : 'a pipeline_step list -> 'a -> DryRun.log_entry list * 'a
