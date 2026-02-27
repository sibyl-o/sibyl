(** Backtest result metrics — PnL, Sharpe, drawdown, trade statistics.

    Computed from the equity curve and trade log after a backtest completes.
    All monetary values in cents. *)

open! Core
open Sibyl_contract.Instrument

(** A single trade record from the backtest. *)
type trade_record =
  { instrument : string
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; at : Time_ns.Alternate_sexp.t
  }
[@@deriving sexp]

(** Equity curve point. *)
type equity_point =
  { time : Time_ns.Alternate_sexp.t
  ; equity_cents : int
  }
[@@deriving sexp]

(** Complete backtest result. *)
type t =
  { initial_equity_cents : int
  ; final_equity_cents : int
  ; pnl_cents : int                 (** final - initial *)
  ; pnl_pct : float                 (** pnl / initial * 100 *)
  ; max_drawdown_pct : float        (** peak-to-trough as percentage *)
  ; sharpe : float                  (** annualized: mean/std * sqrt(252) *)
  ; total_trades : int
  ; win_count : int                 (** equity-up snapshots *)
  ; loss_count : int                (** equity-down snapshots *)
  ; win_rate : float
  ; avg_trade_pnl_cents : float
  ; profit_factor : float           (** gross_profit / gross_loss *)
  ; equity_curve : equity_point list
  ; trades : trade_record list
  ; n_snapshots : int               (** timeline length *)
  ; duration_ms : float             (** wall-clock backtest time *)
  }
[@@deriving sexp]

(** Compute maximum peak-to-trough drawdown as a percentage.
    Returns 0.0 if the curve is empty or all flat. Guards against
    zero peak. *)
let max_drawdown_pct (curve : equity_point list) : float =
  match curve with
  | [] -> 0.0
  | _ ->
    let max_dd =
      List.fold curve ~init:(0, 0.0) ~f:(fun (peak, worst_dd) pt ->
        let e = pt.equity_cents in
        let peak = max peak e in
        let dd =
          if peak = 0 then 0.0
          else
            Float.of_int (peak - e) /. Float.of_int peak *. 100.0
        in
        (peak, Float.max worst_dd dd))
    in
    snd max_dd

(** Compute annualized Sharpe ratio from an equity curve.
    Returns 0.0 if fewer than 2 points or if standard deviation is zero. *)
let compute_sharpe (curve : equity_point list) : float =
  (* Build list of period-over-period returns *)
  let rec returns acc prev = function
    | [] -> List.rev acc
    | pt :: rest ->
      let r =
        if prev = 0 then 0.0
        else Float.of_int (pt.equity_cents - prev) /. Float.of_int prev
      in
      returns (r :: acc) pt.equity_cents rest
  in
  match curve with
  | [] | [_] -> 0.0
  | first :: rest ->
    let rets = returns [] first.equity_cents rest in
    let n = List.length rets in
    if n < 1 then 0.0
    else begin
      let sum = List.fold rets ~init:0.0 ~f:( +. ) in
      let mean = sum /. Float.of_int n in
      let sq_sum =
        List.fold rets ~init:0.0 ~f:(fun acc r ->
          acc +. ((r -. mean) *. (r -. mean)))
      in
      let std = Float.sqrt (sq_sum /. Float.of_int n) in
      if Float.( <= ) std 0.0 then 0.0
      else mean /. std *. Float.sqrt 252.0
    end

(** Count win/loss periods: equity increased vs decreased between
    consecutive curve points. Flat periods count as neither. *)
let count_wins_losses (curve : equity_point list) : int * int =
  let rec go wins losses prev = function
    | [] -> (wins, losses)
    | pt :: rest ->
      let e = pt.equity_cents in
      if e > prev then go (wins + 1) losses e rest
      else if e < prev then go wins (losses + 1) e rest
      else go wins losses e rest
  in
  match curve with
  | [] | [_] -> (0, 0)
  | first :: rest -> go 0 0 first.equity_cents rest

(** Compute profit factor: sum of positive returns / abs(sum of negative
    returns). If no losses, returns [Float.infinity]. If no gains, returns
    0.0. *)
let compute_profit_factor (curve : equity_point list) : float =
  let rec go gains losses prev = function
    | [] -> (gains, losses)
    | pt :: rest ->
      let diff = Float.of_int (pt.equity_cents - prev) in
      if Float.( > ) diff 0.0 then go (gains +. diff) losses pt.equity_cents rest
      else if Float.( < ) diff 0.0 then go gains (losses +. Float.abs diff) pt.equity_cents rest
      else go gains losses pt.equity_cents rest
  in
  match curve with
  | [] | [_] -> 0.0
  | first :: rest ->
    let gains, losses = go 0.0 0.0 first.equity_cents rest in
    if Float.( <= ) losses 0.0 then
      if Float.( > ) gains 0.0 then Float.infinity else 0.0
    else gains /. losses

(** Compute result from raw data. *)
let compute ~initial_equity_cents ~equity_curve ~trades ~n_snapshots ~duration_ms =
  let final_equity_cents =
    match List.last equity_curve with
    | Some pt -> pt.equity_cents
    | None -> initial_equity_cents
  in
  let pnl_cents = final_equity_cents - initial_equity_cents in
  let pnl_pct =
    if initial_equity_cents = 0 then 0.0
    else Float.of_int pnl_cents /. Float.of_int initial_equity_cents *. 100.0
  in
  let max_dd = max_drawdown_pct equity_curve in
  let sharpe = compute_sharpe equity_curve in
  let win_count, loss_count = count_wins_losses equity_curve in
  let total_trades = List.length trades in
  let win_rate =
    let total = win_count + loss_count in
    if total = 0 then 0.0
    else Float.of_int win_count /. Float.of_int total
  in
  let avg_trade_pnl_cents =
    if total_trades = 0 then 0.0
    else Float.of_int pnl_cents /. Float.of_int total_trades
  in
  let profit_factor = compute_profit_factor equity_curve in
  { initial_equity_cents
  ; final_equity_cents
  ; pnl_cents
  ; pnl_pct
  ; max_drawdown_pct = max_dd
  ; sharpe
  ; total_trades
  ; win_count
  ; loss_count
  ; win_rate
  ; avg_trade_pnl_cents
  ; profit_factor
  ; equity_curve
  ; trades
  ; n_snapshots
  ; duration_ms
  }

(** JSON export for analysis/visualization.
    Excludes the full equity_curve and trades to keep output small. *)
let to_json t : Yojson.Safe.t =
  `Assoc
    [ ("initial_equity_cents", `Int t.initial_equity_cents)
    ; ("final_equity_cents", `Int t.final_equity_cents)
    ; ("pnl_cents", `Int t.pnl_cents)
    ; ("pnl_pct", `Float t.pnl_pct)
    ; ("max_drawdown_pct", `Float t.max_drawdown_pct)
    ; ("sharpe", `Float t.sharpe)
    ; ("total_trades", `Int t.total_trades)
    ; ("win_count", `Int t.win_count)
    ; ("loss_count", `Int t.loss_count)
    ; ("win_rate", `Float t.win_rate)
    ; ("avg_trade_pnl_cents", `Float t.avg_trade_pnl_cents)
    ; ("profit_factor", `Float t.profit_factor)
    ; ("n_snapshots", `Int t.n_snapshots)
    ; ("duration_ms", `Float t.duration_ms)
    ; ("equity_curve_length", `Int (List.length t.equity_curve))
    ]

(** Human-readable summary string. *)
let summary_string t =
  sprintf
    "Backtest: %d snapshots, $%.2f PnL (%+.1f%%), Sharpe %.2f, MaxDD \
     -%.1f%%, %d trades, %.0f%% win rate, %.1fms runtime"
    t.n_snapshots
    (Float.of_int t.pnl_cents /. 100.0)
    t.pnl_pct
    t.sharpe
    t.max_drawdown_pct
    t.total_trades
    (t.win_rate *. 100.0)
    t.duration_ms
