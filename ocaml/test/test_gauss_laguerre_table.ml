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
    them moves the pricer closer to the independent adaptive-quadrature oracles
    this repository already pins, by 116x to 667x on the three vectors measured
    (Heston vec0 2.705e-07 -> 4.058e-10; Bates vec0 1.373e-07 -> 9.846e-10;
    Heston put vec2 2.125e-07 -> 1.833e-09). An earlier version of this sentence
    said "7x to 666x", which matched none of them.

    The checks below are properties, not a transcription of somebody else's
    table. A transcription test proves you copied correctly; these prove the
    table IS a Gauss-Laguerre rule, which is the thing that was false.

    TWO corrections to that argument, because both the first version AND its
    first correction were wrong. This paragraph has now been wrong twice about
    its own arithmetic, in a file whose subject is arithmetic, so the numbers
    below are computed rather than recalled.

    (i) Refusing the transcription check was first defended as "the moment
    identity subsumes it". It does not, and the counterexample is real: a
    correct 31-NODE rule passes the whole sweep. The figures were wrong, though.
    Computed: (31!)^2/62! = 2.1486e-18, not the ~4e-19 first written. And m=62
    is not even the binding moment — at m=63 the error term is
    (2n^2+2n+1)(n!)^2/63! with n=31, i.e. 6.7697e-17, some 31x larger. Worst
    over m=0..63 for a 31-node rule is therefore ~6.8e-17, still ~300x under
    the tightest tier. The conclusion holds by a wide margin; three of the four
    numbers used to state it did not.

    (ii) The correction then claimed the [w*exp(x) >= 0.1] floor closes the
    wrong-n hole, because padding a 31-node rule needs w*exp(x) <= ~2.5e-12,
    "five orders under the floor". BOTH halves are wrong and the second is a
    real hole. The allowed w*exp(x) for a pad at node x is
    band * 63! * e^x / x^63, which is MINIMISED near x=63 and GROWS without
    bound beyond it. Computed:

        x =  63   max w*e^x = 1e-11.7    under the floor
        x = 100   max w*e^x = 1e-8.3     under the floor
        x = 134   max w*e^x = 1e-1.5     under the floor
        x = 150   max w*e^x = 1e+2.3     PASSES the floor
        x = 200   max w*e^x = 1e+16.2    PASSES the floor

    So a 31-node rule padded with a far-tail pair — x ~ 150, w ~ 1e-63 — passes
    the length pin, every moment band, the ordering check, and the floor. A
    reviewer constructed exactly that and was right. (Even for in-range padding
    the stated margin was wrong: 0.1 / 2.5e-12 is ~10.6 orders, not five.)

    WHAT THIS MEANT FOR THE REFUSAL, AND WHAT CLOSED IT. The floor closes
    IN-RANGE padding and nothing further, so for two revisions nothing in this
    file excluded a correct rule for the wrong n plus a far-tail pad — and on
    that one point a transcription check IS strictly stronger, since it
    compares against specific digits and rejects any wrong-n rule, padded or
    not. That was a real gap, not a rhetorical one.

    It is now closed, by the largest-node bound in [test_moment_identity]: the
    pad has to sit past x = 136.22 to clear the floor, and the real table's
    largest node is 111.7514, so a bound at 125.0 separates them. The bound is
    itself pinned against that crossing rather than merely asserted to be
    calibrated, because the one constant the closure rests on is exactly the
    one a comment cannot hold. Note what does NOT work, because an earlier
    draft of this note proposed it: a w*exp(x) CEILING cannot close this. Any
    pad that clears the floor can set w*exp(x) = 0.1 exactly, so a ceiling
    above 0.1 excludes no feasible pad and one below 0.1 contradicts the floor.

    So the refusal now stands on its own merits rather than on an unclosed
    hole. A transcription test asserts you copied somebody else's digits, which
    is exactly what the parent PR did correctly while still shipping a broken
    table, because the source formatting had underflowed. The property tests
    catch that class; the node bound catches the wrong-n class; between them
    there is nothing a transcription test would add. *)

let nodes = Sibyl_pricing.Heston.gl_nodes
let weights = Sibyl_pricing.Heston.gl_weights

(* An n-node Gauss-Laguerre rule integrates x^m against e^{-x} on [0,inf)
   EXACTLY for m <= 2n-1, and the exact value is m!. For n=32 that is every m
   up to 63. In EXACT arithmetic those 64 equations determine the 64 unknowns
   and the n-point rule exact to degree 2n-1 is unique, so a table satisfying
   all of them would be THE 32-node rule.

   At a tolerance it is weaker than that, and an earlier version of this
   comment claimed the stronger thing. Satisfying 64 moments to 1e-13 pins the
   table to a neighbourhood, not to a point: a perturbation small enough to
   keep every moment inside 1e-13 survives. Such a perturbation is numerically
   irrelevant to a price, which is the honest defence of this test — not that
   nothing can slip through, but that nothing that slips through matters.

   The bands are measured, not chosen, and they are PER RANGE OF m. A single
   1e-13 band was ~8x headroom at m=63 but 45x at m<=20 (1e-13 / 2.21e-15 — an
   earlier version of this line said 5000x, which is ~100x off), and a reviewer
   pointed out that the slack is where perturbations hide. Measured in 60-digit
   arithmetic over the corrected table:

     m  0-20 : worst 2.21e-15     band 2e-14   (~9x)
     m 21-55 : worst 5.30e-15     band 5e-14   (~9x)
     m 56-63 : worst 1.21e-14     band 1e-13   (~8x)

   Every tier keeps the same ~8-9x margin for libm differences, so tightening
   the low end costs no cross-platform safety. Computed in 60-digit arithmetic
   the errors are unchanged, so the residual is the table's, not float64's —
   which is also how the node defect was found: the previous table could not do
   better than 9e-5 at m=40 no matter what precision it was summed in.

   Honest limit, since this comment retracted an overclaim once already:
   tightening the tiers does NOT kill every perturbation a reviewer named. A
   node[0] += 1e-13 edit moves m=1 by w0*1e-13 = 1.1e-14 and still fits under
   2e-14. It is price-irrelevant by six orders of magnitude; it is not caught. *)
let band_for m = if m <= 20 then 2e-14 else if m <= 55 then 5e-14 else 1e-13

(* The exp-compensation floor: every node must carry w*exp(x) at least this
   much. TWO tests read it and they must read the SAME one.
   [test_no_weight_is_negligible_after_exp_compensation] asserts the real table
   clears it; [test_moment_identity]'s largest-node bound is calibrated AGAINST
   it, because the bound is only valid while no band-compatible pad can clear
   this floor at the bound. Spelled twice, lowering it in the floor test alone
   would move the crossing down past the bound and silently re-open the
   wrong-n hole with the suite green — measured, `0.1 -> 0.01` there plus
   `bound -> 135.0` passes everything. Sharing is safe here for the same reason
   it is safe for the bound: the pin's other side is a pad weight derived from
   the m=63 band and 63!, so it does not move when this does. *)
let exp_compensation_floor = 0.1

(* The worst relative moment error of an ARBITRARY table, so the canary below
   can run the identical computation over a deliberately corrupted copy. Returns
   (worst_rel, worst_m, exceeded) where `exceeded` is true if any m broke its
   band. *)
let moment_scan ~nodes ~weights =
  let factorial = ref 1.0 and worst = ref 0.0 and worst_m = ref 0 and exceeded = ref false in
  for m = 0 to 63 do
    if m > 0 then factorial := !factorial *. float_of_int m;
    let quadrature = ref 0.0 in
    Array.iteri (fun i x -> quadrature := !quadrature +. weights.(i) *. (x ** float_of_int m)) nodes;
    let rel = abs_float (!quadrature -. !factorial) /. !factorial in
    if rel > !worst then (worst := rel; worst_m := m);
    if rel > band_for m then exceeded := true
  done;
  (!worst, !worst_m, !exceeded)

let test_moment_identity () =
  Alcotest.(check int) "one weight per node" (Array.length nodes) (Array.length weights);
  Alcotest.(check int) "thirty-two nodes" 32 (Array.length nodes);
  (* THE LARGEST-NODE BOUND, which closes the wrong-n hole the docstring
     describes. A correct 31-node rule padded with a far-tail pair at x ~ 150,
     w ~ 1e-63 satisfies the length pin, every moment band, the ordering check
     and the w*exp(x) floor — so none of those exclude a rule for the wrong n.
     A bound on the largest node does, because the pad has to sit far out to
     keep its moment-63 contribution inside the band while still clearing the
     floor.

     125.0 is calibrated, not guessed, and the calibration is the whole
     difficulty. Measured: this table's largest node is 111.7514, and the
     allowed w*exp(x) for a pad crosses the 0.1 floor at x = 136.22. So the
     bound must sit strictly between those two, and 125.0 leaves 13.2 of
     headroom above the real table and 11.2 below the crossing. `x_max < 100`,
     proposed as the one-line fix, would REJECT THE CORRECT TABLE; measuring
     rather than guessing is the only reason this assertion is not a build
     break.

     A w*exp(x) CEILING cannot substitute for this, which an earlier draft of
     the follow-up note got wrong: any pad that clears the floor can set
     w*exp(x) = 0.1 exactly, so a ceiling above 0.1 excludes no feasible pad
     and a ceiling below 0.1 contradicts the floor. Only the node bound works.

     AND THE BOUND ITSELF IS PINNED, because a magic number a comment calls
     "calibrated" is calibrated by nothing — the lesson this file already
     learned twice. `125.0 -> 140.0` excludes no real node and no assertion
     here could see it, yet 140 sits PAST the crossing and silently re-admits
     the far-tail pad this bound exists to exclude. Five review legs named that
     mutation.

     The calibration written as an assertion rather than as prose: at the
     bound, take the largest pad weight the m=63 band still admits,
     w = band63 * 63! / x^63, and ask what it contributes to the
     `w*exp(x) >= 0.1` floor that every node must clear. Below the crossing the
     product is under 0.1, so no band-compatible pad there can clear the floor;
     above it, one can. The product is strictly increasing in x through the
     crossing, so this single comparison pins the bound from above while
     leaving every value below the crossing free — which is correct: those are
     equivalent, they exclude the same set of tables.

     BOTH constants this pin rests on are single bindings, and each was a
     second copy first. The bound was spelled again inside the pin, so
     `125.0 -> 140.0` and `-> 150.0` still passed; the floor was spelled again
     in [test_no_weight_is_negligible_after_exp_compensation], so lowering it
     there moved the crossing without moving the bound. Both are the same
     defect the sibling PR was fixing in `arb_slack` the same evening: a second
     copy of a constant tracks nothing. Sharing is safe for each, unlike there,
     because neither side of this comparison is a recomputation of the other —
     the left side is a pad weight from the m=63 band and 63!, the right is the
     floor every node must clear.

     COMPUTED IN LOG SPACE, which is not cosmetic. The ratio form overflows:
     the numerator goes infinite past bound ~539 and the denominator past
     ~78,190, and inf/inf is nan. `Float.compare nan 0.1 >= 0` is FALSE in
     OCaml — verified, because the opposite was asserted during review, and it
     is the kind of thing everyone gets backwards — so the ratio form went
     SILENT at bound = 100000.0 and the hole reopened at the top of the range.
     Logs never overflow, so the pin now holds over the whole domain.

     Measured, green baseline in the same harness, 13/13 as predicted:

       bound -> 130.0, 136.0                  SURVIVE (below the crossing)
       bound -> 137.0, 150.0, 100.0, 100000.0 DIE
       bound -> infinity, nan, -1.0, 0.0      DIE     (the precondition)
       floor -> 0.01 AND bound -> 135.0       DIE     (the composite hole)
       band_for 63 1e-13 -> 1e-10             DIE     (2 failures)
       fact63 loop -> 62, alone and with bound -> 140.0   DIE  (the canary)
       63.0 exponent -> 64.0, alone and with bound -> 144.0   DIE

     One class stays unpinnable and is named rather than chased: WIDENING the
     canary's own bracket (136.0 -> 100.0, or 137.0 -> 200.0) survives. A looser
     bracket still brackets the crossing, so it is conservative, not wrong —
     and no assertion can pin its own tolerance from the inside.

     `floor -> 0.01` on its own SURVIVES, and should: it moves the crossing to
     131.88, still above 125.0, so the bound stays valid. The pin admits every
     bound below the crossing by design — those are equivalent, they exclude
     the same set of tables.

     LOGS HAVE THEIR OWN EDGES, and moving the hole from the top of the domain
     to the bottom would be the same defect mirrored, so all of them were run.
     Every one dies, but they die in three different places — and `infinity`
     died in NONE of them until the precondition above was added, which is the
     finding this paragraph originally missed:

       bound -> 0.0     log 0 = -inf, so log_reach is +inf and this pin fires
       bound -> -1.0    log(-1) = nan and this pin is SILENT (nan sorts below
                        in Float.compare) — the node loop below catches it,
                        because every real node exceeds -1.0
       band_for -> 0.0  log 0 = -inf, so log_reach is -inf and this pin is
                        SILENT — the moment sweep and the tier pin catch it
       floor -> 0.0     log 0 = -inf is the TARGET, so every reach is >= it
                        and this pin fires
       bound -> inf     `finite +. inf -. inf` is nan on the left AND
                        `x >= infinity` is false for every node, so BOTH were
                        silent — closed by the finiteness precondition above

     Two of the four are covered by a different assertion, which is exactly the
     kind of fact that rots: if either neighbour is ever weakened, re-run these
     four rather than assuming the pin still spans its domain. *)
  let largest_node_bound = 125.0 in
  (* ONE integer degree, read by the factorial and by the exponent. Not to stop
     them drifting apart — the canary below catches that — but to make the
     SMALLEST possible mutation a whole step. As two separate literals, `63.0`
     was a float and `63.0 -> 63.05` slid the crossing only 0.46, inside the
     canary's bracket and green. Shared as an int, the minimum mutation is +-1,
     which moves the crossing by 7.7 (the factorial) or 9.1 (the exponent) and
     breaks a bracket ten times narrower. *)
  let tier_degree = 63 in
  let fact_tier =
    let f = ref 1.0 in
    for m = 1 to tier_degree do
      f := !f *. float_of_int m
    done;
    !f
  in
  let log_floor_reach b =
    log (band_for tier_degree) +. log fact_tier +. b
    -. (float_of_int tier_degree *. log b)
  in
  let log_floor = log exp_compensation_floor in
  (* THE BOUND MUST BE FINITE AND POSITIVE. `infinity` is the one value that
     silences BOTH guards below: the pin computes `finite +. inf -. inf` = nan
     and nan sorts below in `Float.compare`, while the node loop asks
     `x >= infinity`, false for every real node.

     The predicate is named and its truth table asserted, because a guard that
     never fires on any test input is a guard whose CONNECTIVE is free. Measured
     before this: `&&` -> `||` survived alone, and survived together with
     `bound -> infinity` — reopening the exact hole this precondition was added
     to close, one operator away. Three reviewers named it. Listing the
     degenerate values makes the connective, the finiteness leg and the
     strictness all load-bearing at once. The residue is honest and stated: an
     editor can still delete a value from the list. *)
  let bound_is_valid b = Float.is_finite b && Float.compare b 0.0 > 0 in
  List.iter
    (fun b ->
      if bound_is_valid b then
        Alcotest.failf
          "bound_is_valid accepts %f. A non-finite or non-positive bound excludes \
           nothing — an infinite one silences the floor-crossing pin (inf -. inf is \
           nan, which sorts below) AND the node loop (no node is >= infinity). The \
           finiteness leg, the connective or the strictness has drifted."
          b)
    [ Float.infinity; Float.neg_infinity; Float.nan; 0.0; -0.0; -1.0 ];
  if not (bound_is_valid largest_node_bound) then
    Alcotest.failf
      "the largest-node bound is %f, which is not finite and positive."
      largest_node_bound;
  (* THE CALIBRATION, pinned from BOTH sides of the crossing. The reach above
     reads three constants of its own, and only `band_for` is watched by
     anything else. 136.0 must stay SILENT and 137.0 must FIRE, which brackets
     the measured crossing (136.2215) to within one unit; the minimum mutation
     of `tier_degree` moves it 7.7 or 9.1, so one unit is ten times wider than
     it needs to be.

     TWO independent `if`s, not one with a connective: `||` -> `&&` survived,
     and survived together with the factorial loop shortened — which is the
     mutation the canary exists to catch, silenced by the operator joining its
     two halves. The same lesson as the precondition above, so it gets the same
     treatment.

     Each leg catches one direction, measured by disabling the other:
     `tier_degree -> 62` is caught ONLY by the 136.0 leg (both the factorial and
     the exponent shrink, and the reach at 136.0 rises to 0.1917, over the floor),
     and `-> 64` ONLY by the 137.0 leg (the reach at 137.0 falls to 0.0711, under
     it). Delete either and the corresponding drift goes silent. That is what
     two-sided means here, and it is why one `if` per side rather than one `if`
     with two clauses.

     What still survives, stated rather than chased: WIDENING the bracket
     (136.0 -> 100.0, or 137.0 -> 200.0). A looser bracket still brackets the
     crossing, so it is conservative rather than wrong — and no assertion of the
     form `|computed - literal| < t` can pin its own `t`, because nothing else
     reads it. Deriving the bracket by solving for the crossing only relocates
     the tolerance into the solver. *)
  if Float.compare (log_floor_reach 136.0) log_floor >= 0 then
    Alcotest.failf
      "the floor-crossing pin fires at 136.0 (reach %.4g against the %.3g floor), \
       below the measured crossing of 136.2215. `tier_degree` or the m=%d band has \
       moved, and the bound below is calibrated against a crossing that is not there \
       any more."
      (exp (log_floor_reach 136.0)) exp_compensation_floor tier_degree;
  if Float.compare (log_floor_reach 137.0) log_floor < 0 then
    Alcotest.failf
      "the floor-crossing pin is SILENT at 137.0 (reach %.4g against the %.3g floor), \
       above the measured crossing of 136.2215. `tier_degree` or the m=%d band has \
       moved, and this pin no longer excludes the pads it was calibrated to exclude."
      (exp (log_floor_reach 137.0)) exp_compensation_floor tier_degree;
  if Float.compare (log_floor_reach largest_node_bound) log_floor >= 0 then
    Alcotest.failf
      "the largest-node bound %.1f is at or past the floor-crossing: the biggest pad \
       the m=%d band (%.1e) admits just below it reaches w*exp(x) = %.4g against the \
       %.3g floor, so such a pad satisfies both and the wrong-n hole is open again. \
       Re-derive the bound below the crossing; do not widen it, and do not lower the \
       floor instead."
      largest_node_bound tier_degree (band_for tier_degree)
      (exp (log_floor_reach largest_node_bound)) exp_compensation_floor;
  (* THE LARGEST NODE, bounded from BOTH sides. Above by the crossing, which is
     the wrong-n exclusion; below by 100.0, which pins the loop's OPERAND.
     Measured: `nodes` -> `weights` survived — every weight is far under 125, so
     the loop simply never fired and the bound bounded nothing. A loop that only
     asserts an upper bound cannot tell which array it was handed. 100.0 is
     safely under the real 111.7514 and far above any weight (the largest is
     ~0.11).

     ONE binding, `scanned`, for the fold and the loop. The first version of
     this check folded over `nodes` in its own statement, so pointing the LOOP
     at `weights` left the fold looking at the right array and the mutation
     survived anyway — a second reference to the thing under test tracks
     nothing, which is the fifth time that exact shape has appeared in this
     file's history. *)
  (* ONE REDUCTION feeds both bounds. The previous version bound `scanned` once
     and then read it TWICE — a fold for the lower check and an `Array.iteri`
     for the upper — so the binding was shared and the USE SITES were not.
     Measured: pointing only the `iteri` at `weights` survived, as did pointing
     it at `[||]`, and so did seeding the fold with `+infinity`. That is the
     same "a second reference tracks nothing" defect this comment used to
     narrate, inside the fix for the previous instance of it. Three reviewers
     named it.

     Checking the maximum IS checking every node — if the largest is under the
     bound, all of them are — so one fold suffices and the per-node loop moves
     to the failure path, where it only names the offending index. A trailing
     `failf` after that loop keeps the failure unconditional, so neutering the
     loop's operand cannot turn a detected violation back into a pass.

     The second-largest comes out of the same fold because the scale floor
     needs it: see below. *)
  let scanned = nodes in
  let largest_node, second_largest_node =
    Array.fold_left
      (fun (m1, m2) x ->
        if Float.compare x m1 > 0 then (x, m1)
        else if Float.compare x m2 > 0 then (m1, x)
        else (m1, m2))
      (Float.neg_infinity, Float.neg_infinity)
      scanned
  in
  (* `node_scale_floor` is not calibrated like the bound above; its job is to
     catch a fold pointed at the wrong array or a truncated one, by magnitude.
     Its valid window is therefore (second largest, largest] = (98.8295,
     111.7514], and it is pinned to exactly that from BOTH sides rather than
     left as one more magic number in a file whose history is magic numbers
     pinned by nothing.

     Measured why both sides are needed. With only the upper side,
     `node_scale_floor -> 0.0` survived, and together with a fold over
     `weights` it survived too, reopening the hole the floor was added to
     close. With only a weights-based lower pin, `-> 98.5` survived and took
     `Array.sub nodes 0 31` with it — dropping the largest node leaves a max of
     98.8295, which clears 98.5. Separating the top TWO values pins the window
     exactly and needs nothing but the nodes themselves. *)
  let node_scale_floor = 100.0 in
  if
    not
      (Float.compare second_largest_node node_scale_floor < 0
      && Float.compare node_scale_floor largest_node <= 0)
  then
    Alcotest.failf
      "the node-scale floor %.1f does not separate the largest scanned value \
       (%.6f) from the next one down (%.6f). The floor exists so that a fold \
       pointed at the wrong array, or at a truncated one, is caught by \
       magnitude; a floor outside (second largest, largest] catches neither."
      node_scale_floor largest_node second_largest_node;
  if Float.compare largest_node largest_node_bound >= 0 then begin
    Array.iteri
      (fun i x ->
        if Float.compare x largest_node_bound >= 0 then
          Alcotest.failf
            "node %d is %.6f, at or beyond the largest-node bound %.1f. The 32-point \
             rule's largest node is 111.7514; a node past this bound is the far-tail \
             pad signature of a rule for the wrong n (see the docstring). If a \
             legitimate table refinement really moved a node out here, re-derive the \
             bound against the floor-crossing at x = 136.22 rather than widening it."
            i x largest_node_bound)
      scanned;
    Alcotest.failf
      "the largest scanned value %.6f is at or beyond the largest-node bound %.1f."
      largest_node largest_node_bound
  end;
  let factorial = ref 1.0 in
  for m = 0 to 63 do
    if m > 0 then factorial := !factorial *. float_of_int m;
    let quadrature = ref 0.0 in
    Array.iteri (fun i x -> quadrature := !quadrature +. weights.(i) *. (x ** float_of_int m)) nodes;
    let rel = abs_float (!quadrature -. !factorial) /. !factorial in
    if rel > band_for m then
      Alcotest.failf
        "Gauss-Laguerre moment m=%d: quadrature %.17g vs exact %d! = %.17g, relative \
         error %.3e exceeds the band %.1e for this m. The node/weight table is not \
         a 32-node Gauss-Laguerre rule."
        m !quadrature m !factorial rel (band_for m)
  done

(* THE CANARY: proof that the test above has the sensitivity it claims.

   A reviewer named the mutation that matters most and it is not to the table —
   it is to this file. Loosen `band_for` to 1e-6, or shorten the sweep to
   `m = 0 to 7`, and the entire defect class this PR exists for becomes
   invisible while every test stays green. Tests do not test themselves: the
   moment sweep cannot notice that it has been blinded.

   So re-run the identical computation over a copy of the table carrying the
   HISTORICAL defect — node 21 wrong by 8.6e-6 relative, which is exactly what
   shipped — and assert it is caught. This fails if the bands are loosened past
   the real defect, if the sweep no longer reaches the m where that defect shows,
   or if `moment_scan` stops looking. It is a control that must FAIL on the
   broken table for the passing result above to mean anything.

   Measured rather than estimated, because the estimate was wrong. That single
   corrupted node gives a worst relative moment error of 9.126e-05 at m=41 — the
   reviewer who proposed loosening the band to 1e-6 as the blinding mutation put
   it at ~4.2e-7, low by about 200x, so 1e-6 does NOT in fact blind this. Both
   named blindings were run and neither blinded:

     band_for -> 1e-6      still caught (9.1e-5 > 1e-6)
     sweep m = 0 to 7      still caught, and this one is worth keeping: the
                           defect shows as 3.27e-14 at m=7, which the TIGHTENED
                           2e-14 low-m tier catches and the old flat 1e-13 band
                           would have missed. Tightening the tiers is what made
                           the truncation non-blinding.

   What does defeat it, verified: `band_for -> 1e-3`, and defeating the control
   itself by perturbing nothing. Both produce the failure message below. *)
let test_the_moment_sweep_catches_the_defect_that_shipped () =
  let corrupted_nodes = Array.copy nodes in
  corrupted_nodes.(21) <- nodes.(21) *. (1.0 +. 8.6e-6);
  let worst, worst_m, exceeded = moment_scan ~nodes:corrupted_nodes ~weights in
  if not exceeded then
    Alcotest.failf
      "the historical node defect (node 21 off by 8.6e-6 relative) produced a worst \
       relative moment error of only %.3e at m=%d, which fits inside the configured \
       bands. The moment sweep can no longer see the defect it exists to catch — \
       check whether `band_for` was loosened or the m range shortened."
      worst worst_m;
  (* And the table actually shipped is inside its bands, scanned the same way. *)
  let clean_worst, clean_m, clean_exceeded = moment_scan ~nodes ~weights in
  if clean_exceeded then
    Alcotest.failf "the shipped table exceeds its own band: %.3e at m=%d" clean_worst clean_m;
  (* THE LOW TIER, which the canary above does not reach. The historical defect
     trips at m=41, in the MIDDLE tier, so `band_for`'s first tier could be
     loosened straight back to the flat 1e-13 this PR replaced and every test
     would stay green — three reviewers named that mutation and running it
     confirmed them.

     A perturbation sized to land BETWEEN the tiers pins it: node 0 shifted by
     5e-13 moves m=1 by w0*5e-13 and gives a worst of 5.643e-14, which exceeds
     the 2e-14 low tier and sits under 1e-13. So this case fails if the low
     tier is widened past ~5.6e-14, and in particular it fails the moment
     anyone restores the flat band. Measured both ways. *)
  (* And the tiers THEMSELVES, values and boundaries, asserted directly.
     Everything above routes through `exceeded`, which is an OR across all m —
     so any one tier that catches the defect masks a sibling that has been
     blinded. Measured: with the low tier pinned below, `5e-14 -> 1e-3` on the
     MIDDLE tier still passes, because the same corruption trips the low tier
     at m=7. No canary can close that; an OR cannot pin its own disjuncts.

     These constants are measured worsts plus ~9x, so their value carries the
     reason and an exact pin is right: changing a tier should force the person
     changing it to re-measure and update this line, which is the prompt the
     band comment asks for. One reviewer proposed exactly this.

     ALL SIXTY-FOUR values, not six samples. Six pinned the two boundaries and
     the three tier values, and what six cannot see is a carve-out for a
     single unsampled m, e.g.
     `if m = 40 then 1e-12 else ...`, widens that band 20x and every test stays
     green — 58 of the 64 band values were unobserved. Restating the whole
     function as data costs one line and removes the class rather than the
     instance.

     The inline tiers below are an independent LITERAL oracle, not
     `List.init 64 (fun m -> (m, band_for m))` — which would be the vacuous
     form, the expected data generated by the code under test. Edit either side
     alone and they disagree. Only a lockstep edit of both survives, and that is
     what review is for. *)
  List.iter
    (fun (m, expected) ->
      let got = band_for m in
      if Float.compare got expected <> 0 then
        Alcotest.failf
          "band_for %d is %.1e, expected %.1e. The tiers are measured worsts plus \
           ~9x headroom; if you are moving one, re-measure it and update the spec in \
           this test in the same commit."
          m got expected)
    (List.init 64 (fun m ->
         (m, if m <= 20 then 2e-14 else if m <= 55 then 5e-14 else 1e-13)));
  let low_tier_nodes = Array.copy nodes in
  low_tier_nodes.(0) <- nodes.(0) +. 5e-13;
  let low_worst, low_m, low_exceeded = moment_scan ~nodes:low_tier_nodes ~weights in
  if not low_exceeded then
    Alcotest.failf
      "a 5e-13 shift of node 0 produced a worst relative moment error of %.3e at \
       m=%d and was NOT caught. That defect is under a flat 1e-13 band and over \
       the 2e-14 low tier, so this failing means the low tier was widened — the \
       exact slack this PR narrowed."
      low_worst low_m;
  (* And the canary must land in its intended WINDOW, not merely somewhere over
     some band. `not low_exceeded` alone is satisfied by any perturbation large
     enough to trip anything, so `5e-13 -> 1e-10` survived it, and the canary
     silently stops discriminating the low tier from the flat band it was
     written to distinguish. Measured: w0 = 0.10921834, so w0 * 5e-13 = 5.4609e-14 at
     m=1, plus the clean table's own constructive m=1 error of ~1.8e-15, giving
     the 5.643e-14 the comment above quotes. Both bounds asserted, so the
     perturbation cannot drift out of the pocket in either direction.

     The window's two ends are `band_for 0` and `band_for 63` BY REFERENCE, not
     a third copy of 2e-14 and 1e-13. They are not independent constants — the
     window IS (the low tier, the flat band), which is the entire claim — so a
     re-tiering now moves the window with it instead of leaving a stale copy
     behind. That is all the reference buys: DRIFT, not loosening. Measured,
     because the distinction has been got wrong in this repo twice this week:
     replacing `band_for 0` with a bare `1e-14` here SURVIVES the suite. It
     must, and no form of this assertion could catch it — the canary lands at
     5.643e-14, which is 2.8x above the low end and 1.8x under the high one, so
     every window whose ends straddle that value is green by construction. What
     the assertion does pin is the canary staying inside the pocket: raise the
     low end past 5.643e-14, or drop the high end below it, and it fails.
     Note where the real protection lives: a mutation of `band_for` ITSELF is
     caught by the sixty-four-literal tier pin above, not here. This window's
     only job is to prove the perturbation still separates the two tiers. *)
  if Float.compare low_worst (band_for 0) <= 0
     || Float.compare low_worst (band_for 63) >= 0
  then
    Alcotest.failf
      "the low-tier canary produced %.3e at m=%d, outside its intended window \
       (%.1e, %.1e). It has to exceed the low tier and sit UNDER the flat band, \
       or it no longer distinguishes the two. Re-size the shift; do not widen \
       this window."
      low_worst low_m (band_for 0) (band_for 63)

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

   This makes "that weight is negligible" a falsifiable claim, and a false one
   for every threshold that would actually bite. An earlier version said a
   magnitude-based skip could not come back without deleting this test; that
   overstated it. A skip keyed on something this does not measure — a weight
   below 1e-50, say, which no node has — would pass untouched and also do no
   harm. What this catches is the skip that matters: one whose threshold sits
   anywhere a real weight lives. *)
let test_no_weight_is_negligible_after_exp_compensation () =
  let smallest = ref infinity and largest = ref neg_infinity in
  Array.iteri
    (fun i w ->
      let contribution = w *. exp nodes.(i) in
      if contribution < !smallest then smallest := contribution;
      if contribution > !largest then largest := contribution)
    weights;
  if !smallest < exp_compensation_floor then
    Alcotest.failf
      "smallest w*exp(x) is %.6g; expected every node to carry at least %.3g. \
       test_moment_identity's largest-node bound is calibrated against this \
       same floor, so lowering it moves that bound's validity too."
      !smallest exp_compensation_floor;
  (* The comment above asserts this factor GROWS with i. Assert it, rather than
     only checking the endpoints: monotone is the property that makes "the high
     nodes contribute least" false at every index, not just at the extremes.
     Measured on the corrected table, the smallest consecutive ratio is 1.0773,
     so strict increase holds with room.

     Asked whether this is a THEOREM for Gauss-Laguerre or an empirical fact of
     n=32, the reviewers split — one gave a proof sketch, another said no, only
     classical results for Christoffel numbers in n. Unresolved, so this is
     asserted as a MEASURED property of the n=32 table and nothing more. If the
     repository ever adopts a different n, expect to re-measure rather than to
     inherit this; the failure message says so. *)
  for i = 1 to Array.length nodes - 1 do
    let prev = weights.(i - 1) *. exp nodes.(i - 1) and cur = weights.(i) *. exp nodes.(i) in
    if not (cur > prev) then
      Alcotest.failf
        "w*exp(x) is not increasing at node %d: %.6g then %.6g. The comment above, \
         and the argument that no high-index weight is negligible, both rest on \
         this growth — if it is genuinely false here, this test is what is wrong."
        i prev cur
  done;
  let last = weights.(31) *. exp nodes.(31) and first = weights.(0) *. exp nodes.(0) in
  if not (last > first) then
    Alcotest.failf "w*exp(x) at the last node (%.6g) does not exceed the first (%.6g)" last first;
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
        ; Alcotest.test_case "the sweep still catches the shipped defect" `Quick
            test_the_moment_sweep_catches_the_defect_that_shipped
        ; Alcotest.test_case "weights positive, nodes ordered" `Quick
            test_every_weight_is_strictly_positive
        ; Alcotest.test_case "no weight negligible after exp compensation" `Quick
            test_no_weight_is_negligible_after_exp_compensation
        ; Alcotest.test_case "Bates shares the table" `Quick test_bates_shares_the_same_table ] )
    ]
