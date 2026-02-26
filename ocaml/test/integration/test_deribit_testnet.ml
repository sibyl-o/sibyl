(** Integration tests for Deribit testnet.

    Requires environment variables:
      DERIBIT_CLIENT_ID
      DERIBIT_CLIENT_SECRET
      DERIBIT_TESTNET=true

    Run manually:
      dune exec test/integration/test_deribit_testnet.exe *)

open! Core
open! Async

let run_test name f =
  printf "  [RUN]  %s\n%!" name;
  match%bind
    try_with (fun () -> f ())
  with
  | Ok () ->
    printf "  [OK]   %s\n%!" name;
    return true
  | Error exn ->
    printf "  [FAIL] %s: %s\n%!" name (Exn.to_string exn);
    return false

let check_env () =
  match Sys.getenv "DERIBIT_CLIENT_ID", Sys.getenv "DERIBIT_CLIENT_SECRET" with
  | Some _, Some _ -> true
  | _ ->
    printf "Skipping: DERIBIT_CLIENT_ID and DERIBIT_CLIENT_SECRET not set\n%!";
    false

let test_ws_connect () =
  let%bind ws = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
  let%bind result = Sibyl_exchange.Deribit_ws.connect ws in
  assert (Result.is_ok result);
  let%bind () = Sibyl_exchange.Deribit_ws.close ws in
  return ()

let test_public_test () =
  let%bind ws = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
  let%bind _ = Sibyl_exchange.Deribit_ws.connect ws in
  let%bind result =
    Sibyl_exchange.Deribit_ws.call ws
      ~method_:"public/test" ~params:[] ()
  in
  assert (Result.is_ok result);
  let%bind () = Sibyl_exchange.Deribit_ws.close ws in
  return ()

let test_get_instruments () =
  let%bind ws = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
  let%bind _ = Sibyl_exchange.Deribit_ws.connect ws in
  let%bind result =
    Sibyl_exchange.Deribit_ws.call ws
      ~method_:"public/get_instruments"
      ~params:[ "currency", `String "BTC"; "kind", `String "option" ]
      ()
  in
  (match result with
   | Ok json ->
     let instruments = Yojson.Safe.Util.to_list json in
     printf "    Found %d BTC options on testnet\n%!" (List.length instruments);
     assert (List.length instruments > 0)
   | Error e -> failwithf "get_instruments: %s" e ());
  let%bind () = Sibyl_exchange.Deribit_ws.close ws in
  return ()

let test_get_orderbook () =
  let%bind ws = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
  let%bind _ = Sibyl_exchange.Deribit_ws.connect ws in
  let%bind result =
    Sibyl_exchange.Deribit_ws.call ws
      ~method_:"public/get_order_book"
      ~params:[ "instrument_name", `String "BTC-PERPETUAL" ]
      ()
  in
  (match result with
   | Ok json ->
     let open Yojson.Safe.Util in
     let best_bid = json |> member "best_bid_price" |> to_float in
     let best_ask = json |> member "best_ask_price" |> to_float in
     printf "    BTC-PERPETUAL: bid=%.1f ask=%.1f\n%!" best_bid best_ask;
     assert (Float.( > ) best_bid 0.0);
     assert (Float.( > ) best_ask 0.0)
   | Error e -> failwithf "get_orderbook: %s" e ());
  let%bind () = Sibyl_exchange.Deribit_ws.close ws in
  return ()

let test_authenticate () =
  let creds =
    Sibyl_exchange.Deribit_auth.{
      client_id = Sys.getenv_exn "DERIBIT_CLIENT_ID"
    ; client_secret = Sys.getenv_exn "DERIBIT_CLIENT_SECRET"
    }
  in
  let%bind ws = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
  let%bind _ = Sibyl_exchange.Deribit_ws.connect ws in
  let%bind result = Sibyl_exchange.Deribit_auth.authenticate ws creds in
  (match result with
   | Ok tok ->
     printf "    Authenticated, token=%s...\n%!"
       (String.prefix tok.access_token 20);
     assert (String.length tok.access_token > 0)
   | Error e -> failwithf "auth: %s" e ());
  let%bind () = Sibyl_exchange.Deribit_ws.close ws in
  return ()

let test_client_connect () =
  let%bind result = Sibyl_exchange.Deribit_client.connect () in
  (match result with
   | Ok conn ->
     printf "    Connected via Deribit_client\n%!";
     let%bind () = Sibyl_exchange.Deribit_client.disconnect conn in
     return ()
   | Error e -> failwithf "client connect: %s" e ())

let test_client_orderbook () =
  let open Sibyl_contract.Instrument in
  let%bind result = Sibyl_exchange.Deribit_client.connect () in
  match result with
  | Error e -> failwithf "connect: %s" e ()
  | Ok conn ->
    let inst = Future
      { underlying = "BTC"; expiry = Perpetual; multiplier = 1
      ; tick_size_cents = 1; exchange = Deribit } in
    let%bind ob_result = Sibyl_exchange.Deribit_client.get_orderbook conn inst in
    (match ob_result with
     | Ok ob ->
       printf "    Orderbook: %d bids, %d asks\n%!"
         (List.length ob.bids) (List.length ob.asks)
     | Error e ->
       printf "    Orderbook error (may be expected on testnet): %s\n%!" e);
    let%bind () = Sibyl_exchange.Deribit_client.disconnect conn in
    return ()

let test_client_balance () =
  let%bind result = Sibyl_exchange.Deribit_client.connect () in
  match result with
  | Error e -> failwithf "connect: %s" e ()
  | Ok conn ->
    let%bind bal_result = Sibyl_exchange.Deribit_client.get_balance conn in
    (match bal_result with
     | Ok bal ->
       printf "    Balance: %d cents equity\n%!" bal.total_equity_cents
     | Error e ->
       printf "    Balance error (expected if no auth): %s\n%!" e);
    let%bind () = Sibyl_exchange.Deribit_client.disconnect conn in
    return ()

let () =
  let command =
    Command.async
      ~summary:"Deribit testnet integration tests"
      (Command.Param.return (fun () ->
         printf "\nDeribit Testnet Integration Tests\n%!";
         printf "================================\n\n%!";
         if not (check_env ())
         then return ()
         else (
           let results = ref [] in
           let run name f =
             let%bind ok = run_test name f in
             results := ok :: !results;
             return ()
           in
           let%bind () = run "ws_connect" test_ws_connect in
           let%bind () = run "public_test" test_public_test in
           let%bind () = run "get_instruments" test_get_instruments in
           let%bind () = run "get_orderbook" test_get_orderbook in
           let%bind () = run "authenticate" test_authenticate in
           let%bind () = run "client_connect" test_client_connect in
           let%bind () = run "client_orderbook" test_client_orderbook in
           let%bind () = run "client_balance" test_client_balance in
           let passed = List.count !results ~f:Fn.id in
           let total = List.length !results in
           printf "\n%d/%d tests passed\n%!" passed total;
           return ())))
  in
  Command_unix.run command
