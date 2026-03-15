(** Token bucket rate limiter for exchange API calls.

    Deribit limits: ~5 matching engine requests/second, ~20 non-matching/second.
    Uses Async.Clock for non-blocking waits.

    Two buckets: "matching" (place/cancel/amend) and "non_matching" (get_xxx).

    Each bucket is serialized via Sequencer to prevent token double-spend
    when multiple Async jobs call [acquire] concurrently. *)

open! Core
open! Async

type bucket =
  { mutable tokens : float
  ; max_tokens : float
  ; refill_rate : float  (** tokens per second *)
  ; mutable last_refill : Time_float.t
  ; seq : unit Throttle.Sequencer.t  (** serializes check-and-decrement *)
  }

type t =
  { matching : bucket      (** place_order, cancel_order *)
  ; non_matching : bucket  (** get_orderbook, get_positions, get_balance *)
  }

let create_bucket ~rate ~now =
  { tokens = rate; max_tokens = rate; refill_rate = rate; last_refill = now
  ; seq = Throttle.Sequencer.create ~continue_on_error:true ()
  }

let create
    ?(matching_rate = 4.0)     (** conservative: 4/s vs 5/s limit *)
    ?(non_matching_rate = 15.0) (** conservative: 15/s vs 20/s limit *)
    ()
  =
  let now = Time_float.now () in
  { matching = create_bucket ~rate:matching_rate ~now
  ; non_matching = create_bucket ~rate:non_matching_rate ~now
  }

(** Refill tokens based on elapsed time. *)
let refill (b : bucket) =
  let now = Time_float.now () in
  let elapsed = Time_float.Span.to_sec (Time_float.diff now b.last_refill) in
  b.tokens <- Float.min b.max_tokens (b.tokens +. elapsed *. b.refill_rate);
  b.last_refill <- now

(** Acquire a token, waiting if necessary. Returns when token is available.
    Serialized via Sequencer so concurrent callers cannot double-spend. *)
let acquire (b : bucket) : unit Deferred.t =
  Throttle.enqueue b.seq (fun () ->
    refill b;
    if Float.(b.tokens >= 1.0) then begin
      b.tokens <- b.tokens -. 1.0;
      return ()
    end else begin
      let wait_s = (1.0 -. b.tokens) /. b.refill_rate in
      let%bind () = after (Time_float.Span.of_sec wait_s) in
      refill b;
      b.tokens <- b.tokens -. 1.0;
      return ()
    end)

(** Acquire from matching bucket (place/cancel orders). *)
let acquire_matching t = acquire t.matching

(** Acquire from non-matching bucket (get data). *)
let acquire_non_matching t = acquire t.non_matching

(** Current token counts (for testing/monitoring). *)
let matching_tokens t =
  refill t.matching;
  t.matching.tokens

let non_matching_tokens t =
  refill t.non_matching;
  t.non_matching.tokens
