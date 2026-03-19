(** Core instrument types for the Sibyl-DX derivatives trading system.

    This module defines the contract algebra — a closed sum type that makes
    invalid instrument states unrepresentable. The compiler enforces
    exhaustive pattern matching: adding a new variant forces updates at
    every call site.

    All monetary values are in cents (1 cent = 1 basis point of probability
    for binary contracts, or $0.01 for derivatives). No floats for money. *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

(** Yojson converters for Core types that don't derive yojson natively. *)
module Yojson_date = struct
  type t = Date.t [@@deriving compare, equal, sexp]

  let t_of_yojson json =
    let s = Ppx_yojson_conv_lib.Yojson_conv.string_of_yojson json in
    Date.of_string s

  let yojson_of_t d =
    Ppx_yojson_conv_lib.Yojson_conv.yojson_of_string (Date.to_string d)
end

(** {1 Enumerations} *)

type currency =
  | USD
  | BTC
  | ETH
[@@deriving compare, equal, sexp, yojson]

type exchange =
  | Deribit
  | IBKR
  | CME
  | Alpaca
  | Kalshi
  | Polymarket
[@@deriving compare, equal, sexp, yojson]

type option_style =
  | European
  | American
[@@deriving compare, equal, sexp, yojson]

type option_type =
  | Call
  | Put
[@@deriving compare, equal, sexp, yojson]

type expiry =
  | Fixed of Yojson_date.t
  | Perpetual
[@@deriving compare, equal, sexp, yojson]

(** {1 Core instrument type} *)

type option_spec =
  { underlying : string
  ; strike_cents : int
  ; option_type : option_type
  ; style : option_style
  ; expiry : Yojson_date.t
  ; multiplier : int
  ; exchange : exchange
  }
[@@deriving compare, equal, sexp, yojson]

type future_spec =
  { underlying : string
  ; expiry : expiry
  ; multiplier : int
  ; tick_size_cents : int
  ; exchange : exchange
  }
[@@deriving compare, equal, sexp, yojson]

type binary_spec =
  { contract_id : string
  ; domain : string
  ; exchange : exchange
  }
[@@deriving compare, equal, sexp, yojson]

(** The core instrument variant. Each arm carries its own record so that
    field access is unambiguous within pattern matches. *)
type instrument =
  | Option of option_spec
  | Future of future_spec
  | Binary of binary_spec
[@@deriving compare, equal, sexp, yojson]

(** {1 Order types} *)

type side =
  | Buy
  | Sell
[@@deriving compare, equal, sexp, yojson]

type order_status =
  | Pending
  | Open
  | Filled
  | Partially_filled
  | Cancelled
  | Rejected
[@@deriving compare, equal, sexp, yojson]

(** Order — uses sexp only (Time_ns fields). *)
type order =
  { id : string
  ; instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; filled_quantity : int
  ; status : order_status
  ; created_at : Time_ns.Alternate_sexp.t
  }
[@@deriving compare, sexp]

(** {1 Position types} *)

type position =
  { instrument : instrument
  ; quantity : int  (** positive = long, negative = short *)
  ; avg_price_cents : int
  ; unrealized_pnl_cents : int
  }
[@@deriving compare, sexp, yojson]

(** {1 Orderbook types} *)

type level =
  { price_cents : int
  ; quantity : int
  }
[@@deriving compare, equal, sexp, yojson]

type orderbook =
  { instrument : instrument
  ; bids : level list
  ; asks : level list
  ; timestamp : Time_ns.Alternate_sexp.t
  }
[@@deriving sexp]

(** {1 Balance} *)

type balance =
  { available_cents : int
  ; total_equity_cents : int
  ; margin_used_cents : int
  ; currency : currency
  }
[@@deriving compare, sexp, yojson]

(** {1 Trade / fill} *)

type fill =
  { order_id : string
  ; instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; timestamp : Time_ns.Alternate_sexp.t
  ; fee_cents : int
  }
[@@deriving sexp]

(** {1 Market data} *)

type market_data =
  { instrument : instrument
  ; bid_cents : int
  ; ask_cents : int
  ; last_cents : int
  ; volume : int
  ; timestamp : Time_ns.Alternate_sexp.t
  }
[@@deriving sexp]

(** {1 Utility functions} *)

let underlying_of = function
  | Option o -> o.underlying
  | Future f -> f.underlying
  | Binary b -> b.contract_id

let exchange_of = function
  | Option o -> Some o.exchange
  | Future f -> Some f.exchange
  | Binary b -> Some b.exchange

let expiry_date_of = function
  | Option o -> Some o.expiry
  | Future f ->
    (match f.expiry with
     | Fixed d -> Some d
     | Perpetual -> None)
  | Binary _ -> None

let is_derivative = function
  | Option _ | Future _ -> true
  | Binary _ -> false

let instrument_to_string = function
  | Option o ->
    let ot = match o.option_type with Call -> "C" | Put -> "P" in
    sprintf
      "%s-%s-%d-%s"
      o.underlying
      (Date.to_string_iso8601_basic o.expiry)
      (o.strike_cents / 100)
      ot
  | Future f ->
    let exp =
      match f.expiry with
      | Fixed d -> Date.to_string_iso8601_basic d
      | Perpetual -> "PERP"
    in
    sprintf "%s-%s" f.underlying exp
  | Binary b -> sprintf "BINARY:%s/%s" b.domain b.contract_id

let exchange_of_string = function
  | "kalshi" -> Kalshi
  | "polymarket" -> Polymarket
  | "deribit" -> Deribit
  | "ibkr" -> IBKR
  | "alpaca" -> Alpaca
  | _ -> Polymarket

let side_sign = function
  | Buy -> 1
  | Sell -> -1

let opposite_side = function
  | Buy -> Sell
  | Sell -> Buy

let mid_price_cents (ob : orderbook) : int option =
  match ob.bids, ob.asks with
  | b :: _, a :: _ -> Some ((b.price_cents + a.price_cents) / 2)
  | _ -> None

let spread_cents (ob : orderbook) : int option =
  match ob.bids, ob.asks with
  | b :: _, a :: _ -> Some (a.price_cents - b.price_cents)
  | _ -> None
