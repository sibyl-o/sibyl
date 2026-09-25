# Weather is a PARTITION, not a threshold ladder (PR #2289, open at 2026-09-19)

**Status: OPEN, REQUEST CHANGES.** Branch `claude/wxgeom-2026-09-18`, head `b4e8b3008`,
worktree `/Users/dro/rice/sibyl-wxgeom`. Full handoff:
`.claude/handoff/2026-09-19/HANDOFF.md`. Raw panel legs:
`.claude/handoff/2026-09-18/panel_r{1,2,3}_*_RAW.md`.

## The venue fact everything rests on

Captured from the Kalshi API 2026-09-18 (`docs/VENUE_FACTS.md`; one unauthenticated curl).
For `KXHIGHCHI-26SEP18`, identical across CHI/DEN/LAX/MIA/NY:

    T70     less     cap=70     "is less than 70 degrees"
    B70.5   between  [70, 71]   "is between 70-71 degrees"
    B72.5   between  [72, 73]
    B74.5   between  [74, 75]
    B76.5   between  [76, 77]
    T77     greater  floor=77   "is greater than 77 degrees"

**The ticker letter carries NO direction.** `T` is the `less` tail at the bottom of a ladder
and the `greater` tail at the top. `B{x}.5` is the INTERVAL `[x, x+1]`. The event is a
partition of integer temperatures — disjoint, exhaustive, exactly one cell settles YES. It
is the same object as a crypto scalar bracket (see `mem:exchanges/kalshi-correlated-bets`).

`strike_type` / `floor_strike` / `cap_strike` are returned per market and are authoritative.
Production discovery still DISCARDS them and re-infers geometry from ticker numerics — open
item, and the reason `cell_cut_points` has to infer at all.

## What the code does now

A cell is a DIFFERENCE of the survival function at its two half-integer cuts:

    less 70    -> Y <= 69     P = 1 - S(69.5)
    [70, 71]                  P = S(69.5) - S(71.5)
    greater 77 -> Y >= 78     P = S(77.5)

`parser.cell_cut_points(strike, event_strikes)` places a contract, refusing (`None`) on any
shape the venue does not list. `model.predict_full` differences a PAVA-pooled ladder built
over `event_cut_points`, and REFUSES (`cell_unplaceable`) rather than emitting a survival
value as if it were a cell. `daily_low`'s canonical is an increasing CDF and is complemented
to a survival curve (`is_cdf`) so one set of formulas serves both metrics.

## The thing to internalise

**A mass-sum invariant proves normalization, NOT event identity.** Two incompatible
representations both sum to 1 while pricing different outcomes. Every defect below passed a
sum-to-1 check. The corollary: when a value changes MEANING, the diff is not the change —
the change is every place that meaning is read. `rg` the consumers BEFORE touching the
producer, and ask of each "is this line still TRUE", not "does it still run".

Consumers caught still reading the old meaning (all fixed in the PR):
- five weather strategies guarded `if prediction is None` while `_no_prediction` returns a
  DICT with a 0.5 placeholder -> a refusal became a tradeable 50% opinion
- `hrrr_override` computed `P(high > strike)` for every leg and blended it with the base;
  on a 95F forecast it returned ~1.0 for the bottom tail, every interval AND the top tail
- the baseline observation recorder looked up contract strikes in a grid of half-integer
  cuts, got `None` for every contract, and went silently dark
- the weather backtester scored refusals as 0.5 forecasts

## Still open (panel, 3 rounds x 7 legs, all 21 returned)

1. `_safe_clamp` on the HRRR blend turns `[0,0,0,0,0,1]` into `[.01x5, .99]` = **1.04**.
   Same clamp removed from the model, left standing here. 6 of 7 legs.
2. `clamp=False` removed ALL bounds, not just `[0.01,0.99]`: `S_lo=1.2, S_hi=1.1` passes
   every guard and publishes a plausible `0.1`. Masked only by an upstream clamp.
3. `is_tradeable` is `TypeIs` and must be `TypeGuard` — `False` does not imply `None`
   because a refusal IS a dict.
4. The fifth consumer is unaudited and the legs name FOUR candidates: `directional.py`
   (holds ALL 5,865 live weather ledger rows), `EnsembleTailHarvester`, `pair_trader`
   internals, and risk/exposure netting (cells are ANTI-correlated where survival legs were
   nested, so a hedge offset inverts rather than approximates).

## The assumption no invariant here can test

Half-integer cuts are a MODELLING CHOICE, not a venue fact. `S(69.5) - S(71.5)` is the mass
of `{70,71}` only if The Weather Company quantizes by nearest-integer rounding. Truncation,
or rounding after a C-to-F conversion, moves every cut by up to a degree — and every cell
still sums to exactly 1. All seven legs said so. Their test: freeze the forecast, rebuild at
offsets d in {0, 0.5, 1.0}, score log-loss on the winning cell over settled events, fitting
per-station bias FIRST (otherwise DEN's station delta elects the wrong d).

Also note: our forecasts are NWS/GFS at a city centroid; settlement is TWC at a named
station (CLIMDW Chicago Midway, CLIDEN, CLILAX, CLIMIA). That station gap is the whole
residual after the geometry fix, and it is boundary-localized.

## Measurements with NO checked-in artifact — do not repeat as fact

48.0% / 85.3% / 99.3% agreement; "216 of 216"; "median 3.459"; "302 of 315";
"139 of 360 single-tail"; "1,376 B / 576 T, 0 shared strikes"; "0 pure-T ladders".
All were real queries against the live ledger. NONE has a script in the repo, so nobody can
reproduce them. The panel flagged this independently in all three rounds. Writing that query
is its own task.
