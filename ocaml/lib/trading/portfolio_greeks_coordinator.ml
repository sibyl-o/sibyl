(** Portfolio Greeks Coordinator — book-level Greeks aggregation and gating.

    Each strategy tracks its own Greeks in isolation. This module aggregates
    across ALL strategies, writes them to IPC for Python/dashboard consumption,
    and exposes a gate function that rejects new signals that would push book
    Greeks outside configured limits.

    Design:
    - [aggregate] sums per-strategy Greeks into a book-level view
    - [would_breach] tests a candidate signal against limits WITHOUT committing
    - [write_ipc] publishes the current book to [/tmp/sibyl-dx/portfolio_greeks.json]
    - [delta_hedge_signal] produces a flattening order if |net_delta| > tolerance

    Limits are config-driven (not hard-coded). Set any limit to None to disable. *)

open! Core

type limits =
  { max_net_delta_dollars : float option   (** Net directional exposure cap *)
  ; max_net_vega_dollars : float option    (** Total vega exposure cap *)
  ; max_net_gamma_dollars : float option   (** Total gamma exposure cap *)
  ; max_absolute_theta_dollars : float option  (** Daily decay cap *)
  ; auto_hedge_delta_threshold : float option  (** Auto-flatten when |delta| > this *)
  }

(* Unit conventions (post-audit):
   - delta_dollars:  Δ × qty × mult × spot  —  dollar P&L per $1 underlying move
   - vega_dollars:   Vega × qty × mult / 100  —  dollar P&L per 1% vol shift
   - gamma_dollars:  0.5 × Γ × (0.01·S)² × qty × mult  —  cash gamma per 1% move

   Pre-audit, gamma was Γ × S² × qty × mult (per unit² move) — ~20,000× larger
   numerically than the per-1% convention. The old `max_net_gamma_dollars=500`
   meant "$500 cash gamma per unit² move" ≈ $0.05 per 1% move — unusably tight.
   The corrected limit reflects a realistic per-1%-move tolerance. *)
let default_limits =
  { max_net_delta_dollars = Some 2000.0        (* $2k per $1 underlying move *)
  ; max_net_vega_dollars = Some 500.0          (* $500 per 1% vol shift *)
  ; max_net_gamma_dollars = Some 50.0          (* $50 cash gamma per 1% move *)
  ; max_absolute_theta_dollars = Some 100.0    (* $100/day max decay *)
  ; auto_hedge_delta_threshold = Some 500.0    (* hedge when > $500 delta *)
  }

let no_limits =
  { max_net_delta_dollars = None
  ; max_net_vega_dollars = None
  ; max_net_gamma_dollars = None
  ; max_absolute_theta_dollars = None
  ; auto_hedge_delta_threshold = None
  }

(** Per-strategy Greeks broken out by name. Useful for dashboard attribution. *)
type strategy_greeks =
  { name : string
  ; greeks : Sibyl_contract.Greeks.t
  }

(** Aggregated book view. *)
type book =
  { total : Sibyl_contract.Greeks.t
  ; per_strategy : strategy_greeks list
  ; n_options_positions : int
  ; n_equity_positions : int
  }

(** Sum per-strategy Greeks into a book. *)
let aggregate ?(n_options_positions = 0) ?(n_equity_positions = 0)
    (strategies : Strategy_intf.strategy list) : book =
  let per_strategy = List.map strategies ~f:(fun s ->
    { name = s.name; greeks = s.portfolio_greeks () })
  in
  let total =
    List.fold per_strategy ~init:Sibyl_contract.Greeks.zero ~f:(fun acc sg ->
      Sibyl_contract.Greeks.add acc sg.greeks)
  in
  { total; per_strategy; n_options_positions; n_equity_positions }

(** Result of a limit check. *)
type check_result =
  | Ok_approved
  | Blocked of string  (** human-readable reason *)

(** Would adding [signal_delta_dollars] etc. to the book breach any limit?
    Does NOT commit — pure check. *)
let would_breach ~(book : book) ~(limits : limits)
    ~(signal_delta_dollars : float)
    ~(signal_vega_dollars : float)
    ~(signal_gamma_dollars : float)
    ?(signal_theta_dollars : float = 0.0)
    () : check_result =
  let new_delta = book.total.delta +. signal_delta_dollars in
  let new_vega = book.total.vega +. signal_vega_dollars in
  let new_gamma = book.total.gamma +. signal_gamma_dollars in
  let new_theta = book.total.theta +. signal_theta_dollars in
  let check_limit name current limit =
    match limit with
    | None -> None
    | Some max_abs when Float.(Float.abs current > max_abs) ->
      Some (sprintf "%s: |%.0f| > $%.0f limit" name current max_abs)
    | Some _ -> None
  in
  match check_limit "net_delta" new_delta limits.max_net_delta_dollars with
  | Some r -> Blocked r
  | None ->
    match check_limit "net_vega" new_vega limits.max_net_vega_dollars with
    | Some r -> Blocked r
    | None ->
      match check_limit "net_gamma" new_gamma limits.max_net_gamma_dollars with
      | Some r -> Blocked r
      | None ->
        match check_limit "net_theta" new_theta
                limits.max_absolute_theta_dollars with
        | Some r -> Blocked r
        | None -> Ok_approved

(** Generate an auto-hedge signal if net delta exceeds threshold.
    Returns None if within tolerance or hedging disabled.

    The hedge is issued on [hedge_instrument] (typically SPY for equity books,
    BTC-PERP for crypto books). *)
let delta_hedge_signal ~(book : book) ~(limits : limits)
    ~(hedge_instrument : Sibyl_contract.Instrument.instrument)
    ~(hedge_price_cents : int)
  : Strategy_intf.signal option =
  match limits.auto_hedge_delta_threshold with
  | None -> None
  | Some threshold ->
    let delta_dollars = book.total.delta in
    if Float.(Float.abs delta_dollars <= threshold) then None
    else if hedge_price_cents <= 0 then None  (* no valid hedge price *)
    else begin
      (* Signed delta: positive means long book, need to SELL to flatten *)
      let side : Sibyl_contract.Instrument.side =
        if Float.(delta_dollars > 0.0) then Sell else Buy
      in
      (* Hedge size in SHARES, not dollars.
         delta_dollars / hedge_price_dollars = shares needed to flatten. *)
      let abs_delta = Float.abs delta_dollars in
      let hedge_price_dollars = Float.of_int hedge_price_cents /. 100.0 in
      let shares_needed = abs_delta /. hedge_price_dollars in
      let qty = Int.max 1 (Float.to_int (Float.round_up shares_needed)) in
      Some Strategy_intf.{
        instrument = hedge_instrument;
        side;
        price_cents = hedge_price_cents;
        quantity = qty;
        reason = sprintf "AUTO-HEDGE: net_delta=$%.0f (threshold $%.0f): %s %d @%dc"
          delta_dollars threshold
          (match side with Buy -> "BUY" | Sell -> "SELL")
          qty hedge_price_cents;
      }
    end

(** Write current book to IPC for Python dashboard. *)
let write_ipc ~(bridge : Sibyl_ipc.Bridge.t) ~(book : book) : unit =
  let msg : Sibyl_ipc.Message.portfolio_greeks_ipc =
    { net_delta = book.total.delta
    ; net_gamma = book.total.gamma
    ; net_vega = book.total.vega
    ; net_theta = book.total.theta
    ; n_options_positions = book.n_options_positions
    ; n_equity_positions = book.n_equity_positions
    ; updated_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc)
    }
  in
  match Sibyl_ipc.Bridge.write_portfolio_greeks bridge msg with
  | Ok () -> ()
  | Error e ->
    eprintf "[portfolio_greeks_coordinator] IPC write failed: %s\n" e

(** Render book summary for logging. *)
let to_string (book : book) : string =
  sprintf "Book Greeks: Δ=%.0f Γ=%.2f Θ=%.0f ν=%.0f (options=%d equity=%d, strategies=%d)"
    book.total.delta book.total.gamma book.total.theta book.total.vega
    book.n_options_positions book.n_equity_positions (List.length book.per_strategy)

(** Estimate per-signal Greeks in dollar terms for gate testing.

    For options: uses Black-Scholes with the instrument's strike and an
    assumed tte. Returns (delta, gamma, vega) in dollars per 1-unit move.

    For equities: delta=±100 per share (options multiplier convention),
    gamma=0, vega=0.

    Returns None if estimation fails (e.g. BS params invalid) — callers
    should interpret None as "let through, coordinator not confident". *)
let estimate_signal_greeks (sig_ : Strategy_intf.signal)
    ~(spot : float) ~(vol : float) ~(rate : float)
  : (float * float * float) option =
  let open Sibyl_contract.Instrument in
  match sig_.instrument with
  | Option opt ->
    let tte = Float.max 0.001
      (Float.of_int (Date.diff opt.expiry (Date.today ~zone:Time_float.Zone.utc))
       /. 365.0) in
    let strike = Float.of_int opt.strike_cents /. 100.0 in
    let option_type = opt.option_type in
    let params : Sibyl_pricing.Black_scholes.params =
      { spot; strike; tte; vol; rate; option_type } in
    (match Sibyl_pricing.Black_scholes.price_and_greeks params with
     | Ok { greeks; _ } ->
       (* Convention — "dollar Greeks" all expressed per-1%-move.
          - Delta$: Δ × qty × mult × spot — dollar exposure to $1 underlying move
          - Gamma$: 0.5 × Γ × (0.01×spot)² × qty × mult — dollar P&L from a 1%
            squared underlying move (the standard "cash gamma" definition).
          - Vega$: OCaml BS returns vega per 1.0 vol unit; divide by 100 to get
            per-1%-vol-shift which is the limit convention.
          Previously gamma was over-stated by 1/(0.5×0.0001) = 20,000x and
          vega by 100x, blocking legitimate small positions. *)
       let sign = match sig_.side with Buy -> 1.0 | Sell -> -1.0 in
       let qty = Float.of_int sig_.quantity in
       let multiplier = Float.of_int opt.multiplier in
       let d = sign *. greeks.delta *. qty *. multiplier *. spot in
       let g =
         sign *. 0.5 *. greeks.gamma *. qty *. multiplier
         *. (0.01 *. spot) *. (0.01 *. spot)
       in
       let v = sign *. greeks.vega *. qty *. multiplier /. 100.0 in
       Some (d, g, v)
     | Error _ -> None)
  | Future _ ->
    (* Equity/future: pure delta exposure *)
    let sign = match sig_.side with Buy -> 1.0 | Sell -> -1.0 in
    let qty = Float.of_int sig_.quantity in
    let delta_dollars = sign *. qty *. spot in
    Some (delta_dollars, 0.0, 0.0)
  | Binary _ ->
    (* Prediction market contracts: binary payoff, no traditional Greeks *)
    None

(** Filter a list of signals, dropping any that would breach book-level Greeks
    limits. Assumes signals are considered independently (sequential addition
    to the book). Returns (approved_signals, blocked_count, block_reasons). *)
let filter_signals ~(book : book) ~(limits : limits)
    ~(spot : float) ~(vol : float) ~(rate : float)
    (signals : Strategy_intf.signal list)
  : Strategy_intf.signal list * int * string list =
  let running_book = ref book in
  let blocked_reasons = ref [] in
  let approved =
    List.filter signals ~f:(fun sig_ ->
      match estimate_signal_greeks sig_ ~spot ~vol ~rate with
      | None ->
        (* Fail-open on estimation failure — coordinator is defense-in-depth,
           not primary risk layer. *)
        true
      | Some (d, g, v) ->
        match would_breach ~book:!running_book ~limits
                ~signal_delta_dollars:d
                ~signal_vega_dollars:v
                ~signal_gamma_dollars:g () with
        | Ok_approved ->
          (* Update running book to account for this signal *)
          let new_greeks : Sibyl_contract.Greeks.t =
            { delta = !running_book.total.delta +. d
            ; gamma = !running_book.total.gamma +. g
            ; theta = !running_book.total.theta
            ; vega = !running_book.total.vega +. v
            ; rho = !running_book.total.rho
            }
          in
          running_book := { !running_book with total = new_greeks };
          true
        | Blocked reason ->
          blocked_reasons :=
            (sprintf "%s: %s" sig_.reason reason) :: !blocked_reasons;
          false)
  in
  approved, List.length signals - List.length approved, !blocked_reasons
