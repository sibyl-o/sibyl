(** The 32-node Gauss-Laguerre table that Heston, Bates and rough Heston all
    integrate with.

    This exists because the table shipped wrong twice, in two independent ways,
    and nothing in the repository could see either.

    The first way was the weights: eleven of them underflowed the source's
    fixed 17-decimal formatting and were written as 0.00000000000000000, and
    all three pricers then carried an `if weight > 0.0` guard that skipped
    them — so a broken table read as an optimisation. The parent commit fixed
    those weights.

    The second way was the nodes, which the parent commit left alone: ten of
    the thirty-two are wrong, up to 8.6e-6 relative at index 21. Correcting
    them moves the pricer 7x to 666x closer to the independent adaptive-
    quadrature oracles this repository already pins.

    The checks below are properties, not a transcription of somebody else's
    table. A transcription test proves you copied correctly; these prove the
    table IS a Gauss-Laguerre rule, which is the thing that was false. *)

let nodes = Sibyl_pricing.Heston.gl_nodes
let weights = Sibyl_pricing.Heston.gl_weights

(* An n-node Gauss-Laguerre rule integrates x^m against e^{-x} on [0,inf)
   EXACTLY for m <= 2n-1, and the exact value is m!. For n=32 that is every m
   up to 63 — and those 64 equations determine the 64 unknowns, so a table
   satisfying all of them IS the 32-node rule. This does not sample the
   table's behaviour; it pins the table uniquely.

   The band is measured, not chosen. With the corrected table the worst
   relative error over the whole range is 1.29e-14, at m=63; 1e-13 leaves
   about 8x for libm differences. Computed in 60-digit arithmetic the errors
   are identical, so the residual is the table's, not float64's — which is
   also how the node defect was found: the previous table could not do better
   than 9e-5 at m=40 no matter what precision it was summed in. *)
let test_moment_identity () =
  Alcotest.(check int) "one weight per node" (Array.length nodes) (Array.length weights);
  Alcotest.(check int) "thirty-two nodes" 32 (Array.length nodes);
  let factorial = ref 1.0 in
  for m = 0 to 63 do
    if m > 0 then factorial := !factorial *. float_of_int m;
    let quadrature = ref 0.0 in
    Array.iteri (fun i x -> quadrature := !quadrature +. weights.(i) *. (x ** float_of_int m)) nodes;
    let rel = abs_float (!quadrature -. !factorial) /. !factorial in
    if rel > 1e-13 then
      Alcotest.failf
        "Gauss-Laguerre moment m=%d: quadrature %.17g vs exact %d! = %.17g, relative \
         error %.3e exceeds 1e-13. The node/weight table is not a 32-node \
         Gauss-Laguerre rule."
        m !quadrature m !factorial rel
  done

(* The tripwire for the defect that actually shipped. A weight of exactly 0.0
   is not a small contribution, it is a deleted node: the rule silently
   becomes a 21-node rule wearing a 32-node label. *)
let test_every_weight_is_strictly_positive () =
  Array.iteri
    (fun i w ->
      if not (w > 0.0) then
        Alcotest.failf
          "weight %d is %.17g. Every Gauss-Laguerre weight is strictly positive; a \
           zero here means the table was written in a fixed-decimal format that \
           underflowed, which is how eleven of these were lost before."
          i w)
    weights;
  Array.iteri
    (fun i x ->
      if i > 0 && not (x > nodes.(i - 1)) then
        Alcotest.failf "node %d (%.17g) does not exceed node %d (%.17g)" i x (i - 1) nodes.(i - 1);
      if not (x > 0.0) then Alcotest.failf "node %d is not positive: %.17g" i x)
    nodes

(* Why the underflowed weights mattered, stated as something that can fail.

   Every integrand here multiplies by exp(x_i) to undo the e^{-x} the rule
   assumes, so the factor that actually enters the sum is w_i * exp(x_i) —
   and that factor GROWS with i, from 0.114 at the first node to 15.39 at the
   last. The eleven weights dropped for being "too small to matter" carried
   the eleven LARGEST such factors.

   This makes "that weight is negligible" a falsifiable claim, and a false
   one. Reintroducing a magnitude-based skip means deleting this test first,
   which is the point of writing it down. *)
let test_no_weight_is_negligible_after_exp_compensation () =
  let smallest = ref infinity and largest = ref neg_infinity in
  Array.iteri
    (fun i w ->
      let contribution = w *. exp nodes.(i) in
      if contribution < !smallest then smallest := contribution;
      if contribution > !largest then largest := contribution)
    weights;
  if !smallest < 0.1 then
    Alcotest.failf "smallest w*exp(x) is %.6g; expected every node to carry at least O(0.1)" !smallest;
  let last = weights.(31) *. exp nodes.(31) and first = weights.(0) *. exp nodes.(0) in
  if not (last > first) then
    Alcotest.failf
      "w*exp(x) at the last node (%.6g) does not exceed the first (%.6g). If that \
       is really so, the premise behind skipping high nodes would hold and this \
       test is the thing that is wrong, not the table."
      last first;
  Alcotest.(check bool) "every contribution stays within O(0.1)-O(100)" true
    (!largest < 100.0 && !smallest > 0.01)

(* Bates used to keep an inline duplicate of this table, kept in step by a
   comment asserting the values were identical. They were — identically
   wrong, so the duplication guaranteed only that both pricers failed the
   same way. The parent commit deduped it; physical equality pins that so a
   copy-paste cannot come back quietly. *)
let test_bates_shares_the_same_table () =
  Alcotest.(check bool) "Bates.gl_nodes IS Heston.gl_nodes" true
    (Sibyl_pricing.Bates.gl_nodes == nodes);
  Alcotest.(check bool) "Bates.gl_weights IS Heston.gl_weights" true
    (Sibyl_pricing.Bates.gl_weights == weights)

let () =
  Alcotest.run
    "gauss_laguerre_table"
    [ ( "quadrature_rule"
      , [ Alcotest.test_case "moment identity m=0..63" `Quick test_moment_identity
        ; Alcotest.test_case "weights positive, nodes ordered" `Quick
            test_every_weight_is_strictly_positive
        ; Alcotest.test_case "no weight negligible after exp compensation" `Quick
            test_no_weight_is_negligible_after_exp_compensation
        ; Alcotest.test_case "Bates shares the table" `Quick test_bates_shares_the_same_table ] )
    ]
