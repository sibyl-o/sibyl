(** Systematic SPX / SPY put-write strategy — public interface.

    See put_write_strategy.ml for the full thesis + implementation
    notes.  This interface is stable; the .ml body may evolve. *)

type config =
  { dte_target : int
  ; target_delta : float
  ; vix_max : float
  ; vvix_trend_max_up_days : int
  ; vix_tail_hedge_max : float
  ; tail_hedge_delta : float
  ; max_bankroll_pct : float
  ; max_drawdown_pct : float
  }

val default_config : config

type regime_input =
  { vix : float
  ; vvix_trend_up_days : int
  ; realized_drawdown_pct : float
  ; is_monday : bool
  }

type decision =
  | Sell_put of { target_delta : float; dte : int; add_tail_hedge : bool }
  | No_trade of string

(** Pure planner.  Given today's regime + config, emit today's action.
    No I/O.  Callable from tests + from the live [on_tick] closure. *)
val decide : config:config -> input:regime_input -> decision

(** Cash reserved for a single short put contract (strike * multiplier,
    capped by bankroll fraction). *)
val cash_reserved_for_put :
  strike:float -> bankroll_usd:float -> config:config -> float

(** Human-readable regime label for a given VIX level.  Used by the
    orchestrator / Slack alerts. *)
val vix_regime : float -> string
