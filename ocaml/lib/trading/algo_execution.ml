(** TWAP and VWAP execution schedulers.

    Produces the same {!Almgren_chriss.trade_slice} type as the optimal
    scheduler, enabling drop-in substitution.

    TWAP splits quantity uniformly across N time steps.
    VWAP splits quantity proportional to a volume profile. *)

open! Core

(* ── TWAP ── *)

type twap_config =
  { n_steps : int
  ; min_slice_quantity : int
  }
[@@deriving sexp]

let default_twap = { n_steps = 10; min_slice_quantity = 1 }

(** Compute a TWAP schedule: uniform split across [n_steps].

    [base = total / n], remainder [total mod n] distributed +1 to the
    first [remainder] slices.  Returns empty list for [total <= 0] or
    [n <= 0]. *)
let twap_schedule (config : twap_config) ~total_quantity =
  let n = config.n_steps in
  if total_quantity <= 0 || n <= 0 then []
  else begin
    let base = total_quantity / n in
    let remainder = total_quantity mod n in
    (* Use Array.init for left-to-right evaluation order *)
    let cumulative = ref 0 in
    let slices = Array.init n ~f:(fun i ->
      let qty = base + (if i < remainder then 1 else 0) in
      let qty = max qty config.min_slice_quantity |> min (total_quantity - !cumulative) in
      cumulative := !cumulative + qty;
      ({ step = i
       ; time_fraction = Float.of_int (i + 1) /. Float.of_int n
       ; quantity = qty
       ; cumulative = !cumulative
       ; remaining = total_quantity - !cumulative
       } : Almgren_chriss.trade_slice))
    in
    Array.to_list slices
    |> List.filter ~f:(fun (s : Almgren_chriss.trade_slice) -> s.quantity > 0)
  end

(* ── VWAP ── *)

type vwap_config =
  { min_slice_quantity : int
  }
[@@deriving sexp]

let default_vwap = { min_slice_quantity = 1 }

(** Compute a VWAP schedule: split proportional to [volume_profile].

    Normalizes profile weights, floor-allocates, then distributes the
    remainder to buckets with the largest fractional residuals.
    Returns empty list for [total <= 0] or empty profile. *)
let vwap_schedule (config : vwap_config) ~total_quantity ~volume_profile =
  let n = Array.length volume_profile in
  if total_quantity <= 0 || n = 0 then []
  else begin
    let total_weight = Array.fold volume_profile ~init:0.0 ~f:( +. ) in
    (* If all weights are zero, fall back to uniform *)
    let weights =
      if Float.(total_weight <= 0.0) then
        Array.create ~len:n (1.0 /. Float.of_int n)
      else
        Array.map volume_profile ~f:(fun w -> w /. total_weight)
    in
    (* Floor allocation *)
    let q = Float.of_int total_quantity in
    let raw = Array.map weights ~f:(fun w -> w *. q) in
    let floored = Array.map raw ~f:(fun v -> Float.to_int (Float.round_down v)) in
    let allocated = Array.fold floored ~init:0 ~f:( + ) in
    let remainder = total_quantity - allocated in
    (* Fractional residuals for remainder distribution *)
    let residuals =
      Array.mapi raw ~f:(fun i v -> (i, v -. Float.of_int floored.(i)))
    in
    (* Sort by descending residual, break ties by index *)
    let sorted =
      Array.sorted_copy residuals ~compare:(fun (i1, r1) (i2, r2) ->
        let c = Float.compare r2 r1 in
        if c <> 0 then c else Int.compare i1 i2)
    in
    (* Give +1 to top [remainder] buckets *)
    for k = 0 to remainder - 1 do
      let (idx, _) = sorted.(k) in
      floored.(idx) <- floored.(idx) + 1
    done;
    (* Enforce min_slice_quantity: accumulate undersized slices into the
       next slice until the minimum is met. *)
    let merged_quantities =
      let acc = ref 0 in
      let result = Queue.create () in
      for i = 0 to n - 1 do
        acc := !acc + floored.(i);
        if !acc >= config.min_slice_quantity || i = n - 1 then begin
          Queue.enqueue result !acc;
          acc := 0
        end
      done;
      Queue.to_array result
    in
    let n_merged = Array.length merged_quantities in
    (* Build slices *)
    let cumulative = ref 0 in
    Array.to_list (Array.mapi merged_quantities ~f:(fun i qty ->
      cumulative := !cumulative + qty;
      ({ step = i
       ; time_fraction = Float.of_int (i + 1) /. Float.of_int n_merged
       ; quantity = qty
       ; cumulative = !cumulative
       ; remaining = total_quantity - !cumulative
       } : Almgren_chriss.trade_slice)))
    |> List.filter ~f:(fun (s : Almgren_chriss.trade_slice) -> s.quantity > 0)
  end
