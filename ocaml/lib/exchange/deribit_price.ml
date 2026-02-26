(** Deribit price converter — crypto-denominated ↔ USD cents.

    Deribit options are priced in the underlying crypto (e.g., BTC options
    have premiums in BTC). Our system uses integer USD cents everywhere.
    This module maintains a mutable spot price cache for conversion. *)

open! Core

type t =
  { mutable btc_usd_cents : int
  ; mutable eth_usd_cents : int
  }

let create ~btc_usd_cents ~eth_usd_cents =
  { btc_usd_cents; eth_usd_cents }

let update_spot t ~underlying ~usd_cents =
  match String.uppercase underlying with
  | "BTC" -> t.btc_usd_cents <- usd_cents
  | "ETH" -> t.eth_usd_cents <- usd_cents
  | _ -> ()

let spot_cents t ~underlying =
  match String.uppercase underlying with
  | "BTC" -> Some t.btc_usd_cents
  | "ETH" -> Some t.eth_usd_cents
  | _ -> None

(** Convert a crypto-denominated price to USD cents.
    E.g., 0.05 BTC at $95,000/BTC = 475000 cents. *)
let to_usd_cents t ~underlying ~crypto_price =
  match spot_cents t ~underlying with
  | None -> 0
  | Some spot ->
    Float.iround_nearest_exn (crypto_price *. Float.of_int spot)

(** Convert USD cents to crypto-denominated price.
    E.g., 475000 cents at $95,000/BTC = 0.05 BTC. *)
let from_usd_cents t ~underlying ~usd_cents =
  match spot_cents t ~underlying with
  | None -> 0.0
  | Some spot when spot = 0 -> 0.0
  | Some spot ->
    Float.of_int usd_cents /. Float.of_int spot
