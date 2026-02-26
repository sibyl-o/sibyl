(** Delta hedging strategy — stub.

    Phase 4: maintain delta-neutral portfolio by hedging options with
    futures/perpetuals. Simplest derivatives strategy — mechanical,
    no ML signals needed.

    Target: keep |portfolio delta| < tolerance_band. When breached,
    hedge with opposite delta in the underlying future/perp. *)

let name = "delta_hedge"

(* Phase 4 implementation *)
let _ = name
