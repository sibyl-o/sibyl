(** Systematic SPX put-write strategy (Track B, 2026-04-24).

    Thesis
    ------
    Sell 30-DTE out-of-the-money puts on SPX (or SPY/XSP for smaller
    accounts) to harvest the volatility risk premium (VRP).  Historically
    VRP is positive ~86% of the time since 1990 (CBOE).  Annualized
    premium capture 4–8% net of frictions on a cash-secured structure,
    higher with SPAN margin leverage.

    Gating logic (from OpenAI o3 recommendation, convergent with
    deep-research postmortem):
      - Entry:   Monday, 10-delta put, 30 DTE (third Friday next month)
      - Filter:  VIX < 30  AND  VVIX not up 3 consecutive days
      - Size:    cash_reserved = min(70% bankroll, assignment_notional)
      - Tail hedge (optional): when VIX < 18, buy 1×2 put spread @ 2-delta
      - Kill:    DD > 12% OR intraday VIX spike > 30 → flatten + halt

    Difference from [csp_strategy.ml]
    ---------------------------------
    csp_strategy gates on Festina single-name conviction (covered call
    / CSP on specific equities like AAPL).  put_write_strategy operates
    on the INDEX — no single-name conviction needed.  Instead it uses
    the market-regime IPC (VIX + macro state) as its gate.

    This module exports PURE logic: given inputs (VIX, VVIX history,
    account state), it emits a signal decision.  The orchestrator
    (bin/main.ml) handles order placement + Festina RegimeIPC read. *)

open! Core

type config =
  { dte_target : int        (** Target days-to-expiry, default 30 *)
  ; target_delta : float    (** Target put delta (absolute), default 0.10 *)
  ; vix_max : float         (** Stand-down threshold, default 30.0 *)
  ; vvix_trend_max_up_days : int (** VVIX rising N consecutive days → skip, default 3 *)
  ; vix_tail_hedge_max : float  (** Below this, buy the 1×2 tail-hedge spread, default 18.0 *)
  ; tail_hedge_delta : float    (** Delta for the long-put tail hedge, default 0.02 *)
  ; max_bankroll_pct : float    (** Max fraction of bankroll in cash-reserved side, default 0.70 *)
  ; max_drawdown_pct : float    (** Kill-switch drawdown, default 0.12 *)
  }

let default_config =
  { dte_target = 30
  ; target_delta = 0.10
  ; vix_max = 30.0
  ; vvix_trend_max_up_days = 3
  ; vix_tail_hedge_max = 18.0
  ; tail_hedge_delta = 0.02
  ; max_bankroll_pct = 0.70
  ; max_drawdown_pct = 0.12
  }

type regime_input =
  { vix : float                  (** Current VIX, e.g. 18.5 *)
  ; vvix_trend_up_days : int     (** Consecutive up-days in VVIX *)
  ; realized_drawdown_pct : float (** Strategy's own running drawdown *)
  ; is_monday : bool             (** Entry only fires on Monday *)
  }

(** Signal decision. [No_trade] carries a machine-readable reason so
    the operator + Slack alert can see which gate fired. *)
type decision =
  | Sell_put of { target_delta : float; dte : int; add_tail_hedge : bool }
  | No_trade of string

(** Pure planner: given current regime + config, decide today's action.
    No I/O. Callable from tests + from the live on_tick closure. *)
let decide ~(config : config) ~(input : regime_input) : decision =
  if Float.(input.realized_drawdown_pct > config.max_drawdown_pct) then
    No_trade (sprintf "kill_switch:drawdown=%.1f%%"
                (input.realized_drawdown_pct *. 100.0))
  else if not input.is_monday then
    No_trade "not_monday_entry_window"
  else if Float.(input.vix > config.vix_max) then
    No_trade (sprintf "vix_above_max=%.1f" input.vix)
  else if input.vvix_trend_up_days >= config.vvix_trend_max_up_days then
    No_trade (sprintf "vvix_rising_%dd" input.vvix_trend_up_days)
  else
    let add_tail_hedge = Float.(input.vix < config.vix_tail_hedge_max) in
    Sell_put
      { target_delta = config.target_delta
      ; dte = config.dte_target
      ; add_tail_hedge
      }

(** Compute how much cash must be reserved for a single short put
    contract given the strike (in dollars) and bankroll cap. *)
let cash_reserved_for_put
    ~(strike : float)
    ~(bankroll_usd : float)
    ~(config : config) : float =
  let assignment_notional = strike *. 100.0 in  (* 100 multiplier on SPX/SPY *)
  Float.min assignment_notional (bankroll_usd *. config.max_bankroll_pct)

(** Typical VIX percentile bands — helpers for the regime gate.  Not
    used by the core decision logic but exposed so the orchestrator +
    dashboard can tag log lines with a regime label. *)
let vix_regime (vix : float) : string =
  if Float.(vix < 14.0) then "complacent"
  else if Float.(vix < 20.0) then "normal"
  else if Float.(vix < 30.0) then "elevated"
  else "stressed"
