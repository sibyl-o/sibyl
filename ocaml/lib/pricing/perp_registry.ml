(** Perpetual-contract spec registry (T2b of crypto-derivatives-depth.md).

    Static metadata for known perpetuals — settlement (linear vs inverse), margin
    (IM/MM tiers), and the Deribit funding model — keyed by underlying. These are
    the PARAMS {!Perp_math} consumes; the gates (T2c) look a spec up by the
    instrument's underlying rather than carrying it on every [future_spec].

    Design refinement vs the scoping note: the note proposed a [perp : perp_spec
    option] field on [future_spec], but that's a mandatory field on the order-path
    type with ~70 construction sites. A registry keyed on underlying is equivalent
    for the gates (perp params are a function of underlying+venue anyway) and
    touches NO order-path type — zero blast radius.

    Coefficients are tagged VERIFY-LIVE: Deribit tunes MM per instrument/tier and
    the spec pages 403 to scrapers, so these are conservative placeholders to be
    replaced by a config / authenticated fetch (a T2c open question). Max leverage
    is DERIVED [1 / im_base] (no separate field, so the two can never disagree). *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

type settlement =
  | Linear   (** USDT/USDC-margined; PnL linear in price *)
  | Inverse  (** coin-margined, USD-quoted; PnL convex in 1/P *)
[@@deriving compare, equal, sexp, yojson]

type margin_spec =
  { im_base : float        (** initial-margin fraction, e.g. 0.02 => 50x max *)
  ; mm_base : float        (** maintenance-margin base fraction *)
  ; size_increment : float (** MM added per coin of |position| *)
  }
[@@deriving compare, equal, sexp, yojson]

(** Deribit premium-with-dampener funding parameters — feed
    {!Perp_math.deribit_funding_8h}. *)
type funding_model =
  { damp : float          (** ±dampener; Deribit = 0.0005 (±0.05%) *)
  ; interest_8h : float   (** interest-rate component (≈0 for crypto) *)
  ; cap : float           (** per-underlying clamp *)
  }
[@@deriving compare, equal, sexp, yojson]

type perp_spec =
  { settlement : settlement
  ; contract_usd : int option  (** inverse only: USD notional per contract, in cents *)
  ; margin : margin_spec
  ; funding : funding_model
  }
[@@deriving compare, equal, sexp, yojson]

(** Max leverage derived from initial margin (no separate field => can't disagree). *)
let max_leverage (m : margin_spec) : float = 1.0 /. m.im_base

let deribit_funding : funding_model = { damp = 0.0005; interest_8h = 0.0; cap = 0.05 }

(** Spec for a known perpetual underlying, or [None] for non-perp underlyings.
    VERIFY-LIVE: Deribit BTC/ETH perpetuals are inverse (coin-margined,
    USD-quoted); im/mm are conservative placeholders pending a live/config source. *)
let lookup ~(underlying : string) : perp_spec option =
  let inverse ~contract_usd_cents =
    Some
      { settlement = Inverse
      ; contract_usd = Some contract_usd_cents
      ; margin = { im_base = 0.02; mm_base = 0.005; size_increment = 0.0 }
      ; funding = deribit_funding
      }
  in
  match String.uppercase underlying with
  | "BTC" -> inverse ~contract_usd_cents:1000 (* $10 / contract *)
  | "ETH" -> inverse ~contract_usd_cents:100 (* $1 / contract *)
  | _ -> None
