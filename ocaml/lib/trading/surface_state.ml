(** Incremental live-risk surface cache (Phase A of docs/scoping/incremental-live-risk.md).

    Holds a Jane Street [Incremental] dependency graph of per-underlying SVI
    surfaces so that a quote/chain tick on ONE underlying refits ONLY that
    underlying's surface — instead of refitting the whole book the way
    {!Live_surface.calibrate_all} does on every [festina-write] batch.

    The expensive node wraps the existing pure {!Live_surface.calibrate_underlying}
    unchanged — no pricing/calibration math is reimplemented here; Incremental
    only decides *what* to recompute.

    Intended to live in a long-lived process (the [serve] daemon), which is the
    only context where retaining the graph across ticks pays off. This module is
    just the container + the selective-recompute machinery; wiring it to the
    [serve] kernel as [surface.*] RPC methods, and deriving the Festina
    vol_term/vrp/stress nodes downstream, are Phase B.

    A standalone proof-of-concept measured ~35x wall-clock on a 40x25 book for a
    single-underlying tick (1 SVI fit vs 40); see the scoping note.

    Threading: a single global Incremental world backs all values (the
    [Incremental.Make ()] instance below). One {!t} per process is the intended
    use; the per-{!t} [recomputes] counter stays correct even if several {!t}
    coexist because each surface node's closure captures its own {!t}. *)

open! Core
module Incr = Incremental.Make ()

(** One underlying's slice of the graph: its live [spot] and [chain] inputs, the
    derived SVI [surface] node, and a long-lived observer that keeps the node
    computed (Incremental only recomputes observed nodes). *)
type cell =
  { spot : float Incr.Var.t
  ; chain : Sibyl_ipc.Message.options_chain_contract list Incr.Var.t
  ; surface : Live_surface.underlying_surface Incr.t
  ; observer : Live_surface.underlying_surface Incr.Observer.t
  }

type t =
  { cells : (string, cell) Hashtbl.t
  ; mutable recomputes : int
      (** Total {!Live_surface.calibrate_underlying} executions since [create].
          The delta across one [stabilize] is the number of surfaces actually
          refit — the metric the [surface.stats] RPC will surface. Incrementing
          inside the node is deliberate, benign instrumentation (a monotonic
          counter; it never affects a node's value). *)
  }

let create () : t = { cells = Hashtbl.create (module String); recomputes = 0 }

let n_underlyings (t : t) : int = Hashtbl.length t.cells
let recomputes (t : t) : int = t.recomputes

(* Build the graph cell for [underlying] on first sight. The surface node is a
   map2 of (spot, chain) through the existing pure calibrator; the counter bump
   records each genuine recompute. *)
let make_cell (t : t) ~(underlying : string) ~(spot : float)
    ~(contracts : Sibyl_ipc.Message.options_chain_contract list) : cell =
  let spot_v = Incr.Var.create spot in
  let chain_v = Incr.Var.create contracts in
  let surface =
    Incr.map2 (Incr.Var.watch spot_v) (Incr.Var.watch chain_v) ~f:(fun spot contracts ->
      t.recomputes <- t.recomputes + 1;
      Live_surface.calibrate_underlying ~underlying ~spot ~contracts)
  in
  { spot = spot_v; chain = chain_v; surface; observer = Incr.observe surface }

(** Set (or create on first sight) the live [spot] + [chain] for one underlying.
    Only this underlying's surface node is marked dirty; siblings are untouched,
    so the next {!stabilize} refits only what changed. *)
let set (t : t) ~(underlying : string) ~(spot : float)
    ~(contracts : Sibyl_ipc.Message.options_chain_contract list) : unit =
  match Hashtbl.find t.cells underlying with
  | Some c ->
    Incr.Var.set c.spot spot;
    Incr.Var.set c.chain contracts
  | None ->
    Hashtbl.set t.cells ~key:underlying ~data:(make_cell t ~underlying ~spot ~contracts)

(** Recompute the dirty subgraph. After this, {!surface} reflects the latest
    inputs. O(changed surfaces), not O(all). *)
let stabilize (_ : t) : unit = Incr.stabilize ()

(** The latest calibrated surface for [underlying], or [None] if never set.
    Call {!stabilize} first to reflect pending {!set}s. *)
let surface (t : t) ~(underlying : string) : Live_surface.underlying_surface option =
  (* [Observer.value] (not value_exn) so a read before the first [stabilize]
     yields None rather than raising out of the kernel handler. *)
  match Hashtbl.find t.cells underlying with
  | None -> None
  | Some c -> (match Incr.Observer.value c.observer with Ok v -> Some v | Error _ -> None)

(** Stateful JSON-RPC dispatch for the [surface.*] kernel methods (Phase B).

    The caller MUST serialize calls (hold a mutex): Incremental is single-threaded
    and the [serve] socket loop is thread-per-connection, so concurrent
    unsynchronized access would corrupt the graph. The pure {!Sibyl_kernel.Handlers}
    path needs no such lock — only this stateful family does.

    Methods:
    - [surface.set]       \{underlying, spot, contracts:[chain]\} -> \{ok\}
    - [surface.stabilize] \{\} -> \{recomputes, n_underlyings\}  (refits dirty subgraph)
    - [surface.get]       \{underlying\} -> \{underlying, spot, n_points, fit_mse, has_svi\}
    - [surface.stats]     \{\} -> \{recomputes, n_underlyings\} *)
let handle_rpc (t : t) (meth : string) (params : Yojson.Safe.t)
  : (Yojson.Safe.t, string) result =
  let module U = Yojson.Safe.Util in
  let stats () =
    `Assoc [ "recomputes", `Int t.recomputes; "n_underlyings", `Int (n_underlyings t) ]
  in
  match meth with
  | "surface.set" ->
    (match U.member "underlying" params, U.member "contracts" params with
     | `String underlying, (`List _ as contracts_j) ->
       (match Or_error.try_with (fun () -> U.to_number (U.member "spot" params)) with
        | Error _ -> Error "surface.set: 'spot' missing or non-numeric"
        | Ok spot ->
          (match
             Or_error.try_with (fun () ->
               U.to_list contracts_j
               |> List.map ~f:Sibyl_ipc.Message.options_chain_contract_of_yojson)
           with
           | Error e -> Error (sprintf "surface.set: bad 'contracts': %s" (Error.to_string_hum e))
           | Ok contracts ->
             set t ~underlying ~spot ~contracts;
             Ok (`Assoc [ "ok", `Bool true ])))
     | _ -> Error "surface.set: need {underlying:string, spot:number, contracts:[...]}")
  | "surface.stabilize" ->
    stabilize t;
    Ok (stats ())
  | "surface.stats" -> Ok (stats ())
  | "surface.get" ->
    (match U.member "underlying" params with
     | `String underlying ->
       (match surface t ~underlying with
        | None -> Error (sprintf "surface.get: unknown underlying '%s'" underlying)
        | Some s ->
          let { Live_surface.underlying = u; spot; n_points; fit_mse; svi_params; contracts = _ } =
            s
          in
          Ok
            (`Assoc
              [ "underlying", `String u
              ; "spot", `Float spot
              ; "n_points", `Int n_points
              ; "fit_mse", `Float (if Float.is_finite fit_mse then fit_mse else -1.0)
              ; "has_svi", `Bool (Option.is_some svi_params)
              ]))
     | _ -> Error "surface.get: need {underlying:string}")
  | other -> Error (sprintf "unknown surface method: %s" other)
