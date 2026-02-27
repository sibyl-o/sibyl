(** Pre-cycle margin utilization gate.

    Checks overall margin used as a fraction of total equity at the
    start of each trading cycle, before any signals are generated.
    Linear scaling between warn and block thresholds for smooth
    position-size degradation.

    Different from position_limits.check_margin_reserve which is per-order. *)

open! Core

type config =
  { warn_threshold : float    (** Start scaling, default 0.60 *)
  ; block_threshold : float   (** Block all new trades, default 0.80 *)
  ; min_scale : float         (** Floor for scaling, default 0.30 *)
  ; enabled : bool
  }
[@@deriving sexp]

let default_config =
  { warn_threshold = 0.60
  ; block_threshold = 0.80
  ; min_scale = 0.30
  ; enabled = true
  }

type result =
  { approved : bool
  ; scale : float
  ; margin_used_pct : float
  ; reason : string
  }

(** Check margin utilization against thresholds.
    [margin_used_cents] and [total_equity_cents] come from balance. *)
let check config ~margin_used_cents ~total_equity_cents =
  if not config.enabled then
    { approved = true; scale = 1.0; margin_used_pct = 0.0
    ; reason = "disabled" }
  else if total_equity_cents <= 0 then
    { approved = false; scale = 0.0; margin_used_pct = 1.0
    ; reason = "zero equity" }
  else
    let pct =
      Float.of_int margin_used_cents /. Float.of_int total_equity_cents
    in
    if Float.(pct < config.warn_threshold) then
      { approved = true; scale = 1.0; margin_used_pct = pct
      ; reason = "ok" }
    else if Float.(pct >= config.block_threshold) then
      { approved = false; scale = 0.0; margin_used_pct = pct
      ; reason = sprintf "margin %.1f%% >= block %.0f%%"
                   (pct *. 100.0) (config.block_threshold *. 100.0) }
    else
      (* Linear interpolation: warn→block maps to 1.0→min_scale *)
      let range = config.block_threshold -. config.warn_threshold in
      let progress = (pct -. config.warn_threshold) /. range in
      let scale = Float.max config.min_scale (1.0 -. progress *. (1.0 -. config.min_scale)) in
      { approved = true; scale; margin_used_pct = pct
      ; reason = sprintf "margin %.1f%%, scale %.2f" (pct *. 100.0) scale }
