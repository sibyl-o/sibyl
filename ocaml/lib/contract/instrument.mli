(** Core instrument types for the Sibyl-DX derivatives trading system.

    All monetary values are in cents. No floats for money. *)

open! Core

(** {1 Yojson converters for Core types} *)

module Yojson_date : sig
  type t = Date.t [@@deriving compare, equal, sexp]
  val t_of_yojson : Yojson.Safe.t -> t
  val yojson_of_t : t -> Yojson.Safe.t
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
  ; quantity : int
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

val underlying_of : instrument -> string
val exchange_of : instrument -> exchange option
val expiry_date_of : instrument -> Date.t option
val is_derivative : instrument -> bool
val instrument_to_string : instrument -> string
val exchange_of_string : string -> exchange
val side_sign : side -> int
val opposite_side : side -> side
val mid_price_cents : orderbook -> int option
val spread_cents : orderbook -> int option
