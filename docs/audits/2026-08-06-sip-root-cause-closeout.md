# #30 closeout — the SIP re-ingest "inversion" root cause (2026-08-06)

## Verdict

The dramatic inversion (+0.1237 → −0.0438 rank IC) that followed the 2026-08-02 SIP
re-ingest was **primarily a measurement-basis artifact, not data corruption** — and
the one live suspect that survived the panel's invalidation of the original A/B has
now been exonerated by the third experiment. Three parts, each evidenced:

## 1. The headline inversion was the ADR-028 sampling bug changing basis

The pre-SIP "+0.1237" was measured on the **retired per-ticker-phase basis**:
`EquitiesModelTrainer._build_feature_matrix` sampled dates positionally inside the
per-ticker loop, so the ragged IEX store yielded ~149 fictional "periods" whose
cross-sections held a median ~27 of 439 names (ADR-028, PR #1644). The SIP store's
uniform coverage forced real shared-calendar cross-sections (50 periods × ~430
names) — the `n_periods 149 → 50 with n_test unchanged` smoking gun in the original
write-up is exactly this, explained. The two A/B runs were never comparable (the
panel's 149-vs-50-date invalidation, now mechanistically accounted for). On the
corrected basis, v7's real number is **+0.0474** (IEX store, deployed artifact) —
positive and modest, not the fictional 0.139 and not the SIP run's −0.044.

## 2. The `volume_basis` column is exonerated — third A/B read 2026-08-06

The detached experiment launched 2026-08-02 (`/home/sibyl/ab_sip_nobasis`, SIP data
with the object-dtype `volume_basis` column STRIPPED) came back **identical to the
with-column SIP run to six decimals**: rank_ic −0.043833, IR −1.5103, hit 0.040,
monotonicity −0.7, n_periods 50. Stripping the column changed nothing ⇒ the cause
is the data shape/basis itself, not the added column.

## 3. What remains real about SIP: assembly defects (measured, still open as debt)

Independent of the model question, the SIP store as ingested has defects that make
it unfit for re-ingest until fixed:

- Corporate-action adjustment divergence on 5/455 tickers (CTRA **5.59×** step,
  DOC 1.52×, GE 1.27×, FDX 1.26×, APTV 1.19×);
- 266 rows where volume_SIP < volume_IEX (impossible for a consolidated tape);
- 233 zero-range bars vs IEX's 26;
- OHLC are NOT feed-invariant (90–96% of rows differ) — the price_fetcher.py
  comment claiming they are was ours and wrong.

## Residual (conditional follow-up, not a blocker)

On real cross-sections, IEX-trained-v7-on-IEX scores +0.047 while v7-on-SIP scored
−0.044. That gap conflates train/serve skew (serving a model features from a basis
it never saw — expected to hurt) with SIP data defects. The controlled test —
retrain-on-SIP vs retrain-on-IEX on the shared calendar — is only worth running
when a SIP-native model is actually wanted, which is gated on fixing the assembly
defects above anyway.

## Standing state (unchanged by this closeout)

- Live store: IEX; `SIBYL_EQUITY_PRICE_FEED=iex` pinned in `/etc/sibyl/env` —
  **remove only when a SIP-native model promotes.**
- SIP snapshot preserved: `/home/sibyl/backups/equities_prices_sip_20260802T122641.tar.gz`.
- Scratch trees `/home/sibyl/ab_pre_sip`, `/home/sibyl/ab_sip_nobasis` are
  symlink-farms safe to delete (done at closeout).
