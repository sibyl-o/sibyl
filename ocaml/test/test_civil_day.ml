(** Shared civil-day reference vectors — OCaml side.

    Loads tests/shared_test_vectors/civil_day_reference.json and verifies that
    [Sibyl_risk.Civil] answers "which day does this instant belong to" exactly as
    Python's [sibyl.civil] does. The matching Python test is
    tests/unit/risk/test_civil_vectors.py, and it reads the SAME file.

    Why this file exists at all. The kill switch derives its daily-loss day in
    both languages, and OCaml's [gated.ml] makes the risk ladder a compile-time
    contract — so the two halves are expected to agree. A parity test that lived
    only in one language would be a restatement of that language's behaviour,
    not a check on it. One file, two readers, no place for drift to hide.

    If a vector fails, one of the two implementations is wrong. Do not edit a
    vector to make a test pass without first establishing which one. *)

open! Core

let vectors_path =
  (* Look upward from cwd for the shared vectors file — works whether we run
     from _build/default/test or from the project root. Same idiom as
     test_bs_vectors.ml. *)
  let candidates =
    [ "../../../../tests/shared_test_vectors/civil_day_reference.json"
    ; "../../../tests/shared_test_vectors/civil_day_reference.json"
    ; "tests/shared_test_vectors/civil_day_reference.json"
    ; "../tests/shared_test_vectors/civil_day_reference.json"
    ]
  in
  match List.find candidates ~f:Sys_unix.file_exists_exn with
  | Some p -> p
  | None -> failwith "civil_day_reference.json not found in any candidate location"
;;

type vector =
  { instant : string
  ; why : string
  ; days : (string * string) list
  }

let load_vectors () =
  match Yojson.Safe.from_file vectors_path with
  | `Assoc top ->
    (match List.Assoc.find top ~equal:String.equal "vectors" with
     | Some (`List vs) ->
       List.map vs ~f:(fun v ->
         match v with
         | `Assoc fields ->
           let str key =
             match List.Assoc.find fields ~equal:String.equal key with
             | Some (`String s) -> s
             | _ -> failwithf "vector missing string field %s" key ()
           in
           let days =
             match List.Assoc.find fields ~equal:String.equal "days" with
             | Some (`Assoc ds) ->
               List.map ds ~f:(fun (k, v) ->
                 match v with
                 | `String s -> k, s
                 | _ -> failwithf "day for basis %s is not a string" k ())
             | _ -> failwith "vector missing days object"
           in
           { instant = str "instant"; why = str "why"; days }
         | _ -> failwith "vector is not an object")
     | _ -> failwith "vectors file has no `vectors` list")
  | _ -> failwith "vectors file is not a JSON object"
;;

let parse_instant iso =
  (* The vectors carry a trailing Z; Time_float_unix parses an explicit UTC
     offset, so normalise Z to +00:00 rather than parsing in the local zone —
     a test that silently read these as host-local time would pass on a UTC
     box and fail on this one, which is the very confusion under test. *)
  let s =
    if String.is_suffix iso ~suffix:"Z"
    then String.drop_suffix iso 1 ^ "+00:00"
    else iso
  in
  Time_float_unix.of_string s
;;

let test_vectors () =
  let vectors = load_vectors () in
  (* An empty or truncated file must fail loudly: a parity test that silently
     checks nothing is worse than no parity test, because it reports green. *)
  Alcotest.(check bool) "loaded a non-trivial vector set" true (List.length vectors >= 10);
  List.iter vectors ~f:(fun v ->
    let instant = parse_instant v.instant in
    List.iter v.days ~f:(fun (basis_name, expected) ->
      match Sibyl_risk.Civil.of_name basis_name with
      | None -> Alcotest.failf "vectors name a basis OCaml does not have: %s" basis_name
      | Some basis ->
        let got = Date.to_string (Sibyl_risk.Civil.civil_day basis instant) in
        Alcotest.(check string)
          (Printf.sprintf "%s @ %s (%s)" v.instant basis_name v.why)
          expected
          got))
;;

let test_every_basis_is_covered () =
  (* Guards the direction a vector file drifts in practice: someone adds a basis
     to both implementations and the vectors keep passing because they never
     mention it. *)
  let vectors = load_vectors () in
  let covered =
    List.concat_map vectors ~f:(fun v -> List.map v.days ~f:fst)
    |> List.dedup_and_sort ~compare:String.compare
  in
  List.iter
    [ "KALSHI_ET"; "NYSE_SESSION"; "CME_TRADE_DATE"; "VENUE_UTC"; "INTERNAL_UTC" ]
    ~f:(fun name ->
      Alcotest.(check bool)
        (Printf.sprintf "vectors cover basis %s" name)
        true
        (List.mem covered name ~equal:String.equal))
;;

let test_day_key_carries_the_basis () =
  (* The tag is what makes a restored day key interpretable. Between 20:00 and
     24:00 Eastern the bare string "2026-09-08" is a valid day under both the old
     UTC rule and the new Eastern one, and it means different days. *)
  let instant = parse_instant "2026-09-09T00:30:00Z" in
  Alcotest.(check string)
    "Eastern key"
    "2026-09-08@KALSHI_ET"
    (Sibyl_risk.Civil.day_key Sibyl_risk.Civil.Kalshi_et instant);
  Alcotest.(check string)
    "UTC key on the same instant"
    "2026-09-09@INTERNAL_UTC"
    (Sibyl_risk.Civil.day_key Sibyl_risk.Civil.Internal_utc instant)
;;

let test_name_roundtrips () =
  List.iter
    [ Sibyl_risk.Civil.Kalshi_et
    ; Nyse_session
    ; Cme_trade_date
    ; Venue_utc
    ; Internal_utc
    ]
    ~f:(fun b ->
      let n = Sibyl_risk.Civil.name b in
      match Sibyl_risk.Civil.of_name n with
      | Some b' ->
        Alcotest.(check bool) (Printf.sprintf "%s roundtrips" n) true (Sibyl_risk.Civil.equal b b')
      | None -> Alcotest.failf "name %s does not parse back" n);
  (* A typo must not resolve to anything. Falling back to UTC on an unreadable
     basis is the silencing direction: the book would run on the wrong calendar
     and say nothing. *)
  Alcotest.(check bool) "a typo does not resolve" true (Option.is_none (Sibyl_risk.Civil.of_name "KALSHI_EST"));
  Alcotest.(check bool) "lowercase does not resolve" true (Option.is_none (Sibyl_risk.Civil.of_name "kalshi_et"))
;;


let test_of_name_exn_refuses_an_unknown_basis () =
  (* [of_name] returning None is only half the contract. The config path needs a
     resolver that STOPS, because the alternative -- seating the book on a
     default calendar -- produces a book that runs the wrong daily-loss day and
     reports nothing wrong. *)
  Alcotest.check_raises
    "a typo'd basis raises"
    (Failure
       "unknown civil-day basis \"KALSHI_EST\" -- expected one of KALSHI_ET, \
        NYSE_SESSION, CME_TRADE_DATE, VENUE_UTC, INTERNAL_UTC")
    (fun () -> ignore (Sibyl_risk.Civil.of_name_exn "KALSHI_EST" : Sibyl_risk.Civil.t));
  Alcotest.check_raises
    "an empty basis raises"
    (Failure
       "unknown civil-day basis \"\" -- expected one of KALSHI_ET, NYSE_SESSION, \
        CME_TRADE_DATE, VENUE_UTC, INTERNAL_UTC")
    (fun () -> ignore (Sibyl_risk.Civil.of_name_exn "" : Sibyl_risk.Civil.t));
  (* and it still resolves the real ones *)
  Alcotest.(check bool)
    "a valid name resolves"
    true
    (Sibyl_risk.Civil.equal Sibyl_risk.Civil.Cme_trade_date
       (Sibyl_risk.Civil.of_name_exn "CME_TRADE_DATE"))
;;

let test_the_live_engine_actually_resolves_its_configured_basis () =
  (* A structural pin on bin/main.ml, which is an executable and so cannot be
     called from here.

     Everything else in this file would stay green if the engine ignored the
     config and took the default: the config would still declare a basis, the
     basis would still resolve, and the book would still run on UTC. This asserts
     the one line that connects them. *)
  let path =
    let candidates = [ "../../../bin/main.ml"; "../bin/main.ml"; "bin/main.ml"; "ocaml/bin/main.ml" ] in
    match List.find candidates ~f:Sys_unix.file_exists_exn with
    | Some p -> p
    | None -> failwith "bin/main.ml not found from any candidate location"
  in
  let src = In_channel.read_all path in
  Alcotest.(check bool)
    "the engine reads risk.day_basis"
    true
    (String.is_substring src ~substring:"Civil.of_name_exn config.risk.day_basis");
  Alcotest.(check bool)
    "and an undeclared basis is announced rather than assumed"
    true
    (String.is_substring src ~substring:"String.is_empty config.risk.day_basis");
  Alcotest.(check bool)
    "and passes it to the kill switch"
    true
    (String.is_substring src ~substring:"~config:ks_config ~basis ()")
;;

let () =
  Alcotest.run
    "civil_day"
    [ ( "parity"
      , [ Alcotest.test_case "shared vectors" `Quick test_vectors
        ; Alcotest.test_case "every basis covered" `Quick test_every_basis_is_covered
        ] )
    ; ( "day_key"
      , [ Alcotest.test_case "carries the basis" `Quick test_day_key_carries_the_basis
        ; Alcotest.test_case "names roundtrip" `Quick test_name_roundtrips
        ] )
    ; ( "resolution"
      , [ Alcotest.test_case "of_name_exn refuses an unknown basis" `Quick
            test_of_name_exn_refuses_an_unknown_basis
        ; Alcotest.test_case "the engine resolves its configured basis" `Quick
            test_the_live_engine_actually_resolves_its_configured_basis
        ] )
    ]
;;
