(** Regime-conditional parameter adaptation.

    Maps (direction, vol_level) → multiplicative scaling factors via 3×3
    lookup tables.  Each matrix is indexed [direction_row][vol_col]. *)

(** Multiplicative scaling factors applied to strategy parameters. *)
type adaptation =
  { tolerance_mult : float       (** delta hedge tolerance *)
  ; spread_mult : float          (** market maker spread *)
  ; position_cap_mult : float    (** market maker max position *)
  ; entry_z_mult : float         (** vol arb entry z-score *)
  }

let default_adaptation =
  { tolerance_mult = 1.0
  ; spread_mult = 1.0
  ; position_cap_mult = 1.0
  ; entry_z_mult = 1.0
  }

(* ── 3×3 matrices ────────────────────────────────────────────────────
   Rows  = [Bull; Neutral; Bear]      (int_of_direction: 0, 1, 2)
   Cols  = [Low_vol; Normal_vol; High_vol]  (int_of_vol_level: 0, 1, 2) *)

(** Tolerance (delta hedge) — relaxed when trending + low vol. *)
let tolerance_matrix =
  [| [| 1.5; 1.2; 0.8 |]   (* Bull *)
   ; [| 1.2; 1.0; 0.7 |]   (* Neutral *)
   ; [| 0.8; 0.6; 0.5 |]   (* Bear *)
  |]

(** Spread (market maker) — widens in stress. *)
let spread_matrix =
  [| [| 0.8; 1.0; 1.5 |]   (* Bull *)
   ; [| 0.9; 1.0; 1.8 |]   (* Neutral *)
   ; [| 1.2; 1.5; 2.5 |]   (* Bear *)
  |]

(** Position cap (market maker) — shrinks in high-vol / bearish. *)
let position_cap_matrix =
  [| [| 1.0; 1.0; 0.8 |]   (* Bull *)
   ; [| 1.0; 1.0; 0.6 |]   (* Neutral *)
   ; [| 0.8; 0.6; 0.5 |]   (* Bear *)
  |]

(** Entry Z (vol arb) — easier entry when calm, tighter when volatile. *)
let entry_z_matrix =
  [| [| 1.3; 1.0; 0.8 |]   (* Bull *)
   ; [| 1.0; 1.0; 0.7 |]   (* Neutral *)
   ; [| 0.8; 0.7; 0.6 |]   (* Bear *)
  |]

(** Look up a value from a 3×3 matrix given direction and vol_level. *)
let lookup matrix (dir : Regime.direction) (vol : Regime.vol_level) : float =
  let r = Regime.int_of_direction dir in
  let c = Regime.int_of_vol_level vol in
  matrix.(r).(c)

(** Produce an [adaptation] record for the current regime state. *)
let adapt (state : Regime.regime_state) : adaptation =
  let dir = state.direction in
  let vol = state.vol_level in
  { tolerance_mult = lookup tolerance_matrix dir vol
  ; spread_mult = lookup spread_matrix dir vol
  ; position_cap_mult = lookup position_cap_matrix dir vol
  ; entry_z_mult = lookup entry_z_matrix dir vol
  }
