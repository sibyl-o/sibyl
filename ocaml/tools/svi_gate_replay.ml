(** Replay a production [options_chain.json] through the SVI fit gate.

    For every underlying with a spot price it runs the SAME vol-point
    construction as [Live_surface.calibrate_underlying], scores the chain
    with [Vol_surface.fit_candidate] (relative RMSE = total-variance RMSE
    / mean market total variance) and reports whether the fit is accepted
    under the pre-2026-09-15 predicate (MSE / mean_w <= 0.15, in units of
    total variance) and the current one (RMSE / mean_w <= 0.15,
    dimensionless). The current verdict is cross-checked against the real
    [calibrate_underlying], so the replica cannot drift from the code.

    Usage:  dune exec tools/svi_gate_replay.exe -- [ipc_dir]
    [ipc_dir] defaults to [/tmp/sibyl-dx], the production IPC directory
    written by scripts/options_chain_service.py and
    scripts/spot_prices_service.py. Exit status 1 on a replica mismatch. *)

open! Core
module Svi = Sibyl_pricing.Vol_surface
module Live = Sibyl_trading.Live_surface
module Msg = Sibyl_ipc.Message

let bar = Svi.max_relative_rmse

let read_spots path =
  match Yojson.Safe.from_file path with
  | `Assoc kvs ->
    (match List.Assoc.find kvs ~equal:String.equal "prices" with
     | Some (`Assoc prices) ->
       List.filter_map prices ~f:(fun (ticker, v) ->
         match v with
         | `Float f -> Some (ticker, f)
         | `Int i -> Some (ticker, Float.of_int i)
         | _ -> None)
     | _ -> [])
  | _ -> []

(* The vol-point construction of [Live_surface.calibrate_underlying] — called,
   not copied, so the replay cannot drift from what it replays. *)
let vol_points ~spot (contracts : Msg.options_chain_contract list) =
  List.map (Live.usable_contracts ~spot ~rate:Live.default_rate contracts)
    ~f:(Live.vol_point_of ~spot)

type row =
  { ticker : string
  ; n_contracts : int
  ; n_valid : int
  ; relative_rmse : float
  ; mean_w : float
  ; constraints_ok : bool
  ; old_accept : bool
  ; new_accept : bool
  }

let quantile sorted q =
  let n = Array.length sorted in
  if n = 0 then Float.nan
  else sorted.(Int.min (n - 1) (Int.of_float (Float.round_down (q *. Float.of_int n))))

let () =
  let argv = Sys.get_argv () in
  let dir = if Array.length argv > 1 then argv.(1) else "/tmp/sibyl-dx" in
  let chain =
    Msg.options_chain_queue_of_yojson (Yojson.Safe.from_file (dir ^/ "options_chain.json"))
  in
  let spots = read_spots (dir ^/ "spot_prices.json") in
  printf "chain updated_at=%s tickers=%d contracts=%d spots=%d\n"
    chain.updated_at (List.length chain.tickers) chain.total_contracts (List.length spots);
  let no_spot = ref 0 and too_few = ref 0 and mismatches = ref 0 in
  let rows =
    List.filter_map chain.tickers ~f:(fun t ->
      match List.Assoc.find spots ~equal:String.equal t.underlying with
      | None -> Int.incr no_spot; None
      | Some spot when not (Float.is_finite spot && Float.(spot > 0.0)) ->
        Int.incr no_spot; None
      | Some spot ->
        let pts = vol_points ~spot t.contracts in
        let valid = List.filter pts ~f:Svi.is_valid_point in
        (match Svi.fit_candidate pts ~spot with
         | None -> Int.incr too_few; None
         | Some (p, relative_rmse) ->
           let mean_w =
             List.sum (module Float) valid ~f:(fun q -> q.iv *. q.iv *. q.tte_years)
             /. Float.of_int (List.length valid)
           in
           let constraints_ok =
             Float.(p.b > 0.0) && Float.(Float.abs p.rho < 1.0) && Float.(p.sigma > 0.0)
           in
           (* Old gate, in its own NEGATIVE form: [b <= 0 || |rho| >= 1 ||
              sigma <= 0 || MSE / mean_w > 0.15] rejects, MSE = (rel * mean_w)^2.
              Every comparison is false on NaN, so NaN params AND a NaN score
              passed it; a positive-form replica ([constraints_ok &&]) refused
              them and understated what the old gate let through. Its
              [mean_w <= 0 -> residual] branch cannot fire here: every valid
              point has w > 0 ([Svi.is_valid_point]). *)
           let old_accept =
             not
               (Float.(p.b <= 0.0)
                || Float.(Float.abs p.rho >= 1.0)
                || Float.(p.sigma <= 0.0)
                || Float.(relative_rmse *. relative_rmse *. mean_w > bar))
           in
           (* The current gate is CALLED, not replicated: the replica omitted
              the finiteness checks on a/m/b/sigma/rho and the [>= 0.0] bound. *)
           let new_accept = Svi.accepts_candidate p ~relative_rmse in
           let live =
             Live.calibrate_underlying ~underlying:t.underlying ~spot ~contracts:t.contracts
           in
           if Bool.(Option.is_some live.svi_params <> new_accept) then Int.incr mismatches;
           Some
             { ticker = t.underlying; n_contracts = List.length t.contracts
             ; n_valid = List.length valid; relative_rmse; mean_w; constraints_ok
             ; old_accept; new_accept }))
  in
  printf "%-8s %5s %5s %10s %10s %7s %7s\n" "ticker" "n" "valid" "rel_rmse" "mean_w" "old" "new";
  List.iter rows ~f:(fun r ->
    printf "%-8s %5d %5d %10.4f %10.5f %7s %7s\n" r.ticker r.n_contracts r.n_valid
      r.relative_rmse r.mean_w
      (if r.old_accept then "accept" else "reject")
      (if r.new_accept then "accept" else "reject"));
  let n = List.length rows in
  let olds = List.count rows ~f:(fun r -> r.old_accept) in
  let news = List.count rows ~f:(fun r -> r.new_accept) in
  printf "\nfittable underlyings: %d (no spot: %d, fewer than %d valid points: %d)\n"
    n !no_spot Svi.min_fit_points !too_few;
  printf "old predicate (MSE/mean_w <= %.2f):  %d accepted\n" bar olds;
  printf "new predicate (RMSE/mean_w <= %.2f): %d accepted\n" bar news;
  printf "newly rejected: %d, newly accepted: %d\n"
    (List.count rows ~f:(fun r -> r.old_accept && not r.new_accept))
    (List.count rows ~f:(fun r -> r.new_accept && not r.old_accept));
  printf "replica vs calibrate_underlying mismatches: %d\n" !mismatches;
  let sorted =
    List.filter_map rows ~f:(fun r ->
      if r.constraints_ok && Float.is_finite r.relative_rmse then Some r.relative_rmse else None)
    |> Array.of_list
  in
  Array.sort sorted ~compare:Float.compare;
  printf "relative RMSE quantiles (constraint-satisfying fits, n=%d): \
          p10=%.4f p25=%.4f p50=%.4f p75=%.4f p90=%.4f max=%.4f\n"
    (Array.length sorted) (quantile sorted 0.10) (quantile sorted 0.25)
    (quantile sorted 0.50) (quantile sorted 0.75) (quantile sorted 0.90) (quantile sorted 1.0);
  List.iter [ 0.05; 0.10; 0.15; 0.20; 0.30; 0.50; 1.0 ] ~f:(fun b ->
    printf "  bar %.2f would accept %d / %d\n" b
      (Array.count sorted ~f:(fun r -> Float.(r <= b))) (Array.length sorted));
  if !mismatches > 0 then exit 1
