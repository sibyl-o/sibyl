(** Kyle's Lambda — streaming linear market impact estimator.

    Kyle (1985) linear impact model: ΔP = α + λ·V + ε

    Maintains a ring buffer of (price_change, signed_volume) observations
    and fits via 2×2 ridge OLS using Cramer's rule.

    λ measures the price impact per unit of signed order flow: higher λ
    means less liquid markets (more information per trade).

    Reference: Kyle (1985), "Continuous Auctions and Insider Trading",
    Econometrica. *)

open! Core

type config =
  { window : int            (** Rolling window size, default 100 *)
  ; min_observations : int  (** Min data to fit, default 20 *)
  ; regularization : float  (** Ridge penalty, default 1e-8 *)
  }
[@@deriving sexp]

let default_config = { window = 100; min_observations = 20; regularization = 1e-8 }

type t =
  { config : config
  ; buffer : (float * float) Queue.t  (** (price_change, signed_volume) *)
  ; mutable lambda : float option
  ; mutable alpha : float option
  ; mutable r_squared : float option
  }

(** Create a new Kyle's Lambda estimator. *)
let create ?(config = default_config) () =
  { config
  ; buffer = Queue.create ()
  ; lambda = None
  ; alpha = None
  ; r_squared = None
  }

(** Refit the 2×2 ridge OLS: [α; λ] = (X'X + reg·I)⁻¹ X'y.

    X = [1, v₁; 1, v₂; ...], y = [p₁; p₂; ...]

    X'X + reg·I = [[n + reg, Σv], [Σv, Σv² + reg]]
    X'y         = [Σp, Σpv]

    Solved via Cramer's rule on the 2×2 system. *)
let refit t =
  let n = Queue.length t.buffer in
  if n < t.config.min_observations || n < 2 then begin
    t.alpha <- None;
    t.lambda <- None;
    t.r_squared <- None
  end else begin
    let n_f = Float.of_int n in
    let reg = t.config.regularization in
    (* Accumulate sufficient statistics in a single pass *)
    let sum_v = ref 0.0 in
    let sum_v2 = ref 0.0 in
    let sum_p = ref 0.0 in
    let sum_pv = ref 0.0 in
    Queue.iter t.buffer ~f:(fun (p, v) ->
      sum_v := !sum_v +. v;
      sum_v2 := !sum_v2 +. (v *. v);
      sum_p := !sum_p +. p;
      sum_pv := !sum_pv +. (p *. v));
    (* Cramer's rule on (X'X + reg·I) *)
    let a11 = n_f +. reg in
    let a12 = !sum_v in
    let a22 = !sum_v2 +. reg in
    let det = (a11 *. a22) -. (a12 *. a12) in
    if Float.(Float.abs det < 1e-15) then begin
      t.alpha <- None;
      t.lambda <- None;
      t.r_squared <- None
    end else begin
      let alpha = (a22 *. !sum_p -. a12 *. !sum_pv) /. det in
      let lambda = (a11 *. !sum_pv -. a12 *. !sum_p) /. det in
      t.alpha <- Some alpha;
      t.lambda <- Some lambda;
      (* R² = 1 - SS_res / SS_tot *)
      let p_bar = !sum_p /. n_f in
      let ss_tot = ref 0.0 in
      let ss_res = ref 0.0 in
      Queue.iter t.buffer ~f:(fun (p, v) ->
        let y_hat = alpha +. (lambda *. v) in
        ss_res := !ss_res +. ((p -. y_hat) *. (p -. y_hat));
        ss_tot := !ss_tot +. ((p -. p_bar) *. (p -. p_bar)));
      if Float.(!ss_tot < 1e-15) then
        t.r_squared <- Some 1.0
      else
        t.r_squared <- Some (1.0 -. !ss_res /. !ss_tot)
    end
  end

(** Update with a new observation and refit. *)
let update t ~price_change ~signed_volume =
  Queue.enqueue t.buffer (price_change, signed_volume);
  (* Evict oldest if window exceeded *)
  while Queue.length t.buffer > t.config.window do
    ignore (Queue.dequeue_exn t.buffer : float * float)
  done;
  refit t

(** Current lambda estimate. *)
let lambda t = t.lambda

(** Current alpha (intercept) estimate. *)
let alpha t = t.alpha

(** Current R² goodness of fit. *)
let r_squared t = t.r_squared

(** Number of observations in the buffer. *)
let n_observations t = Queue.length t.buffer

(** Serialize state to JSON for checkpointing. *)
let snapshot t : Yojson.Safe.t =
  let obs = Queue.to_list t.buffer in
  let obs_json = List.map obs ~f:(fun (p, v) ->
    `List [ `Float p; `Float v ])
  in
  `Assoc
    [ ("observations", `List obs_json)
    ; ("lambda", match t.lambda with Some v -> `Float v | None -> `Null)
    ; ("alpha", match t.alpha with Some v -> `Float v | None -> `Null)
    ; ("r_squared", match t.r_squared with Some v -> `Float v | None -> `Null)
    ]

(** Restore state from a JSON snapshot. *)
let restore t (json : Yojson.Safe.t) =
  match json with
  | `Assoc fields ->
    let obs =
      match List.Assoc.find fields ~equal:String.equal "observations" with
      | Some (`List items) ->
        List.filter_map items ~f:(fun item ->
          match item with
          | `List [ `Float p; `Float v ] -> Some (p, v)
          | _ -> None)
      | _ -> []
    in
    Queue.clear t.buffer;
    List.iter obs ~f:(fun pair -> Queue.enqueue t.buffer pair);
    refit t
  | _ -> ()
