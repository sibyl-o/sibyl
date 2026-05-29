(** Multicore parallelism helpers (OCaml-5 Domains via domainslib) — roadmap D3.

    For embarrassingly-parallel, CPU-bound, PURE work over independent items
    (e.g. per-underlying SVI/Bates calibration in {!Live_surface.calibrate_all}).

    DANGER: domainslib and Jane Street Async do NOT compose — never call these
    from inside an Async-scheduled computation. Confine to synchronous batch
    paths (the `festina-write` CLI is the intended caller).

    Default is SEQUENTIAL (num_domains = 1): {!map} is then exactly [List.map]
    (deterministic, no pool spawned), so enabling this changes nothing until the
    operator opts in via [SIBYL_DX_CALIB_DOMAINS]. *)

open! Core

(** Degree of parallelism for calibration-style work. 1 (default) = sequential.
    [SIBYL_DX_CALIB_DOMAINS] requests a count, clamped to
    [Domain.recommended_domain_count ()] and floored at 1. *)
let calib_domains () =
  let recommended = Domain.recommended_domain_count () in
  let requested =
    match Sys.getenv "SIBYL_DX_CALIB_DOMAINS" with
    | Some s -> (try Int.of_string s with _ -> 1)
    | None -> 1
  in
  Int.max 1 (Int.min requested recommended)

(** Parallel map over [xs], preserving order. With effective parallelism <= 1
    (or <= 1 element) this is exactly [List.map] — no pool is spawned, fully
    deterministic. Each [f] MUST be pure and independent (no shared mutable
    state); reads of an immutable-for-the-call structure are fine. *)
let map ?num_domains ~(f : 'a -> 'b) (xs : 'a list) : 'b list =
  let n = match num_domains with Some n -> n | None -> calib_domains () in
  if n <= 1 || List.length xs <= 1
  then List.map xs ~f
  else (
    let arr = Array.of_list xs in
    let len = Array.length arr in
    let out : 'b option array = Array.create ~len None in
    let pool = Domainslib.Task.setup_pool ~num_domains:(n - 1) () in
    Exn.protect
      ~f:(fun () ->
        Domainslib.Task.run pool (fun () ->
          Domainslib.Task.parallel_for
            ~start:0
            ~finish:(len - 1)
            ~body:(fun i -> out.(i) <- Some (f arr.(i)))
            pool))
      ~finally:(fun () -> Domainslib.Task.teardown_pool pool);
    Array.to_list out |> List.map ~f:(fun o -> Option.value_exn o))
