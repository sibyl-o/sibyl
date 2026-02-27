(** Bouchaud power-law transient impact model.

    Models price impact as: G(v, t) = eta * v^delta * t^(-gamma)

    where v = order size fraction, t = time horizon in seconds.
    Self-calibrates from fill history via log-log 3x3 ridge OLS.

    Reference: Bouchaud et al. (2003), "Fluctuations and Response in
    Financial Markets: The Subtle Nature of Random Price Changes". *)

open! Core

type config =
  { eta : float                  (** Impact coefficient, default 1.0 *)
  ; delta : float                (** Size exponent, default 0.5 *)
  ; gamma : float                (** Decay exponent, default 0.5 *)
  ; min_calibration_fills : int  (** Min fills before calibrating, default 20 *)
  ; recalibrate_interval : int   (** Recalibrate every N fills, default 100 *)
  ; regularization : float       (** Ridge penalty, default 1e-6 *)
  }
[@@deriving sexp]

let default_config =
  { eta = 1.0
  ; delta = 0.5
  ; gamma = 0.5
  ; min_calibration_fills = 20
  ; recalibrate_interval = 100
  ; regularization = 1e-6
  }

type observation =
  { impact_bps : float
  ; order_size_frac : float
  ; time_horizon_s : float
  }

type t =
  { mutable config : config
  ; mutable observations : observation list  (** Reverse chronological *)
  ; mutable fills_since_calibration : int
  ; mutable calibrated : bool
  }

let create ?(config = default_config) () =
  { config
  ; observations = []
  ; fills_since_calibration = 0
  ; calibrated = false
  }

(** Predict impact in BPS: eta * v^delta * t^(-gamma).
    Returns 0.0 for v <= 0 or t <= 0. Clamped to [0, 1000]. *)
let predict_impact_bps t ~order_size_frac ~time_horizon_s =
  if Float.(order_size_frac <= 0.0) || Float.(time_horizon_s <= 0.0)
  then 0.0
  else
    let raw =
      t.config.eta
      *. Float.( ** ) order_size_frac t.config.delta
      *. Float.( ** ) time_horizon_s (Float.neg t.config.gamma)
    in
    Float.clamp_exn raw ~min:0.0 ~max:1000.0

(** Solve 3x3 linear system Ax = b via Gaussian elimination with
    partial pivoting. Returns None on singular/degenerate systems. *)
let solve_3x3 (a : float array array) (b : float array) : float array option =
  let n = 3 in
  (* Copy to avoid mutating input *)
  let m = Array.init n ~f:(fun i -> Array.copy a.(i)) in
  let rhs = Array.copy b in
  (* Forward elimination with partial pivoting *)
  let ok = ref true in
  for col = 0 to n - 2 do
    if !ok then begin
      (* Find pivot *)
      let max_row = ref col in
      let max_val = ref (Float.abs m.(col).(col)) in
      for row = col + 1 to n - 1 do
        let v = Float.abs m.(row).(col) in
        if Float.(v > !max_val) then begin
          max_row := row;
          max_val := v
        end
      done;
      if Float.(!max_val < 1e-15) then
        ok := false
      else begin
        (* Swap rows *)
        if !max_row <> col then begin
          let tmp_row = m.(col) in
          m.(col) <- m.(!max_row);
          m.(!max_row) <- tmp_row;
          let tmp_b = rhs.(col) in
          rhs.(col) <- rhs.(!max_row);
          rhs.(!max_row) <- tmp_b
        end;
        (* Eliminate below *)
        for row = col + 1 to n - 1 do
          let factor = m.(row).(col) /. m.(col).(col) in
          for k = col to n - 1 do
            m.(row).(k) <- m.(row).(k) -. factor *. m.(col).(k)
          done;
          rhs.(row) <- rhs.(row) -. factor *. rhs.(col)
        done
      end
    end
  done;
  if not !ok then None
  else
    let last = n - 1 in
    if Float.(Float.abs m.(last).(last) < 1e-15) then None
  else begin
    (* Back substitution *)
    let x = Array.create ~len:n 0.0 in
    for i = n - 1 downto 0 do
      let sum = ref rhs.(i) in
      for j = i + 1 to n - 1 do
        sum := !sum -. m.(i).(j) *. x.(j)
      done;
      x.(i) <- !sum /. m.(i).(i)
    done;
    Some x
  end

(** Calibrate eta/delta/gamma from observations using log-log ridge OLS.

    Model: log(|impact|) = beta0 + beta1 * log(v) + beta2 * log(t)
    Then: eta = exp(beta0), delta = beta1, gamma = -beta2

    Builds normal equations X'X + reg*I and X'y, solves 3x3. *)
let calibrate t =
  (* Filter valid observations: v > 0, t > 0, impact <> 0 *)
  let valid =
    List.filter t.observations ~f:(fun obs ->
      Float.(obs.order_size_frac > 0.0)
      && Float.(obs.time_horizon_s > 0.0)
      && Float.(Float.abs obs.impact_bps > 0.0))
  in
  if List.length valid < t.config.min_calibration_fills then ()
  else begin
    (* Build log-space data *)
    let data =
      List.map valid ~f:(fun obs ->
        let log_v = Float.log obs.order_size_frac in
        let log_t = Float.log obs.time_horizon_s in
        let log_impact = Float.log (Float.abs obs.impact_bps) in
        (log_v, log_t, log_impact))
    in
    (* Build X'X + reg*I (3x3) and X'y (3x1) *)
    let xtx = Array.init 3 ~f:(fun _ -> Array.create ~len:3 0.0) in
    let xty = Array.create ~len:3 0.0 in
    List.iter data ~f:(fun (log_v, log_t, log_impact) ->
      let row = [| 1.0; log_v; log_t |] in
      for i = 0 to 2 do
        for j = 0 to 2 do
          xtx.(i).(j) <- xtx.(i).(j) +. row.(i) *. row.(j)
        done;
        xty.(i) <- xty.(i) +. row.(i) *. log_impact
      done);
    (* Add ridge regularization to diagonal *)
    let reg = t.config.regularization in
    for i = 0 to 2 do
      xtx.(i).(i) <- xtx.(i).(i) +. reg
    done;
    (* Solve *)
    match solve_3x3 xtx xty with
    | None -> ()  (* Singular: keep current params *)
    | Some beta ->
      let new_eta = Float.exp beta.(0) in
      let new_delta = beta.(1) in
      let new_gamma = Float.neg beta.(2) in
      (* Sanity checks *)
      if Float.(new_eta > 0.0)
         && Float.(new_eta < 1e6)
         && Float.is_finite new_delta
         && Float.is_finite new_gamma
      then begin
        t.config <- { t.config with eta = new_eta; delta = new_delta; gamma = new_gamma };
        t.calibrated <- true;
        t.fills_since_calibration <- 0
      end
  end

(** Record an observation. Auto-calibrates after recalibrate_interval fills. *)
let add_observation t obs =
  t.observations <- obs :: t.observations;
  t.fills_since_calibration <- t.fills_since_calibration + 1;
  if t.fills_since_calibration >= t.config.recalibrate_interval then
    calibrate t

(** Serialize state to JSON for persistence. *)
let snapshot t : Yojson.Safe.t =
  `Assoc
    [ "eta", `Float t.config.eta
    ; "delta", `Float t.config.delta
    ; "gamma", `Float t.config.gamma
    ; "calibrated", `Bool t.calibrated
    ; "fills_since_calibration", `Int t.fills_since_calibration
    ]

(** Restore state from JSON. Silently ignores missing/invalid keys. *)
let restore t (json : Yojson.Safe.t) =
  match json with
  | `Assoc fields ->
    let get_float key =
      match List.Assoc.find fields ~equal:String.equal key with
      | Some (`Float f) -> Some f
      | Some (`Int i) -> Some (Float.of_int i)
      | _ -> None
    in
    let get_bool key =
      match List.Assoc.find fields ~equal:String.equal key with
      | Some (`Bool b) -> Some b | _ -> None
    in
    let get_int key =
      match List.Assoc.find fields ~equal:String.equal key with
      | Some (`Int i) -> Some i | _ -> None
    in
    Option.iter (get_float "eta") ~f:(fun v ->
      t.config <- { t.config with eta = v });
    Option.iter (get_float "delta") ~f:(fun v ->
      t.config <- { t.config with delta = v });
    Option.iter (get_float "gamma") ~f:(fun v ->
      t.config <- { t.config with gamma = v });
    Option.iter (get_bool "calibrated") ~f:(fun v ->
      t.calibrated <- v);
    Option.iter (get_int "fills_since_calibration") ~f:(fun v ->
      t.fills_since_calibration <- v)
  | _ -> ()  (* non-object JSON: silently ignore *)
