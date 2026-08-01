(* Trade_log: strategy-tagged fill lines byte-compatible with the Python
   options trade log (options_trade_log.py / options_sleeve.py replay). *)
open! Core

let mk_order ~status ~filled_quantity : Sibyl_contract.Instrument.order =
  { id = "srv-abc-123"
  ; instrument =
      Sibyl_contract.Instrument.Option
        { underlying = "SPY"
        ; strike_cents = 45000
        ; expiry = Date.of_string "2026-08-21"
        ; option_type = Put
        ; style = American
        ; multiplier = 100
        ; exchange = Alpaca
        }
  ; side = Sell
  ; price_cents = 185
  ; quantity = 2
  ; filled_quantity
  ; status
  ; created_at = Time_ns.now ()
  }

let read_lines path = In_channel.read_lines path

let () =
  (* dune runs each test in its own sandbox dir — a cwd-relative path is
     isolated per run (no Core_unix/temp-dir dependency needed). *)
  let path = "test_trade_log_output.jsonl" in
  (* 1. A filled placement writes one line with the OCC symbol + limit price. *)
  Sibyl_trading.Trade_log.append_to ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:2)
    ();
  (match read_lines path with
   | [ line ] ->
     let json = Yojson.Safe.from_string line in
     let open Yojson.Safe.Util in
     assert (String.equal (json |> member "strategy" |> to_string) "vrp_harvest");
     assert (String.equal (json |> member "request_id" |> to_string) "srv-abc-123");
     assert (String.equal (json |> member "status" |> to_string) "filled");
     assert (json |> member "fill_price_cents" |> to_int = 185);
     assert (json |> member "filled_quantity" |> to_int = 2);
     assert (Poly.equal (json |> member "error") `Null);
     (* Build provenance (2026-07-31): `Null with SIBYL_BUILD_SHA unset, i.e.
        the line records honest ignorance rather than a guessed sha. This
        writer feeds sibyl-strat@, which produces the Aug-19 Family-A fills and
        is Restart=always — it can re-import new code unattended, so the stamp
        is the only way to attribute a measurement window to a build after the
        fact. Byte-compatible with the Python writer's identical key. *)
     assert (Poly.equal (json |> member "build_sha") `Null);
     (match json |> member "legs" |> to_list with
      | [ leg ] ->
        assert (String.equal (leg |> member "symbol" |> to_string) "SPY260821P00450000");
        assert (String.equal (leg |> member "side" |> to_string) "sell");
        assert (leg |> member "qty" |> to_int = 2);
        assert (leg |> member "limit_price_cents" |> to_int = 185);
        (* Wave-3 ratio_spread schema: a known fill carries per-leg filled_qty. *)
        assert (leg |> member "filled_qty" |> to_int = 2)
      | legs -> failwithf "expected 1 leg, got %d" (List.length legs) ())
   | lines -> failwithf "expected 1 line, got %d" (List.length lines) ());
  (* 2. Pending placement (async fill) logs status=filled with filled_quantity=0
        -> the Python ledger's legacy fallback books full qty at limit price
        (the pre-registered limit-price booking convention). *)
  Sibyl_trading.Trade_log.append_to ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Pending ~filled_quantity:0)
    ();
  (match read_lines path with
   | [ _; line2 ] ->
     let json = Yojson.Safe.from_string line2 in
     let open Yojson.Safe.Util in
     assert (String.equal (json |> member "status" |> to_string) "filled");
     assert (json |> member "filled_quantity" |> to_int = 0);
     (* filled_quantity=0 = unknown at ack time -> per-leg filled_qty is Null,
        PRESERVING the Python ledger's legacy full-qty fallback (a 0 would
        instead book nothing forever). *)
     (match json |> member "legs" |> to_list with
      | [ leg ] -> assert (Poly.equal (leg |> member "filled_qty") `Null)
      | legs -> failwithf "expected 1 leg, got %d" (List.length legs) ())
   | lines -> failwithf "expected 2 lines, got %d" (List.length lines) ());
  (* 3. Rejected / Cancelled placements write NOTHING. *)
  Sibyl_trading.Trade_log.append_to ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Rejected ~filled_quantity:0)
    ();
  assert (List.length (read_lines path) = 2);
  (* 4. The env-gated wrapper is a no-op when SIBYL_DX_TRADE_LOG is unset. *)
  Sibyl_trading.Trade_log.append ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:1)
    ();
  assert (List.length (read_lines path) = 2);
  (* 5. Default (no book): the NBBO fields are present and Null. *)
  (match read_lines path with
   | line :: _ ->
     let json = Yojson.Safe.from_string line in
     let open Yojson.Safe.Util in
     assert (Poly.equal (json |> member "bid_cents") `Null);
     assert (Poly.equal (json |> member "ask_cents") `Null);
     assert (Poly.equal (json |> member "quote_ts") `Null)
   | [] -> failwith "expected at least one line");
  (* 6. With ?book: best bid/ask + quote_ts captured; empty sides stay Null. *)
  let inst = (mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:1).instrument in
  let book : Sibyl_contract.Instrument.orderbook =
    { instrument = inst
    ; bids = [ { price_cents = 180; quantity = 5 }; { price_cents = 175; quantity = 9 } ]
    ; asks = [ { price_cents = 190; quantity = 7 } ]
    ; timestamp = Time_ns.now ()
    }
  in
  Sibyl_trading.Trade_log.append_to ~book ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:2)
    ();
  (match List.last (read_lines path) with
   | Some line ->
     let json = Yojson.Safe.from_string line in
     let open Yojson.Safe.Util in
     assert (json |> member "bid_cents" |> to_int = 180);
     assert (json |> member "ask_cents" |> to_int = 190);
     assert (String.length (json |> member "quote_ts" |> to_string) > 0)
   | None -> failwith "expected a last line");
  let empty_book : Sibyl_contract.Instrument.orderbook =
    { instrument = inst; bids = []; asks = []; timestamp = Time_ns.now () }
  in
  Sibyl_trading.Trade_log.append_to ~book:empty_book ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:2)
    ();
  (match List.last (read_lines path) with
   | Some line ->
     let json = Yojson.Safe.from_string line in
     let open Yojson.Safe.Util in
     assert (Poly.equal (json |> member "bid_cents") `Null);
     assert (Poly.equal (json |> member "ask_cents") `Null);
     assert (String.length (json |> member "quote_ts" |> to_string) > 0)
   | None -> failwith "expected a last line");
  printf "test_trade_log: OK\n"
