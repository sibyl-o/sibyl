# SEC EDGAR Scout — Design Doc (Sibyl)

**Status:** Research / pre-implementation
**Author:** Research subagent
**Date:** 2026-04-24
**Scope:** Daily cron on private GMK mini-PC; raw filings -> local 70B Ollama model -> anomaly-scored JSON -> human review queue. No autonomous trading.

---

## 1. EDGAR Access & Rate Limits

**Identification.** SEC's Fair Access policy requires every automated client to send a `User-Agent` header identifying the operator. SEC's documented format is essentially `Sample Company Name AdminContact@<company>.com` — a free-form string containing a real email. EDGAR will 403 requests with a generic `python-requests/*` UA. We will use: `Sibyl-Research doldham@gmail.com`.

**Rate limit.** SEC enforces **10 requests/second per IP**, aggregated across all machines/processes; exceeding it triggers a temporary block. We will pace at **5 req/s** with token-bucket throttle and exponential back-off on 429/403.

**Endpoints we'll use (in priority order):**
- `https://www.sec.gov/Archives/edgar/full-index/{YYYY}/QTR{1-4}/` — daily full-index files (`master.idx`, `form.idx`). Refreshed nightly starting ~22:00 ET, usually complete within a few hours. This is the canonical "what filed today" feed.
- `https://www.sec.gov/Archives/edgar/data/{CIK}/{accession-no-stripped}/` — raw filing documents (HTML/XBRL/exhibits).
- `https://data.sec.gov/submissions/CIK{10-digit}.json` — per-issuer JSON of all submissions (no auth, no key).
- `https://data.sec.gov/api/xbrl/companyfacts/CIK{10-digit}.json` — historical XBRL facts for cross-checks.
- Bulk archives `https://www.sec.gov/Archives/edgar/Feed/` and `submissions.zip` / `companyfacts.zip` (rebuilt nightly ~03:00 ET) — only used for backfill, not daily polling.
- `efts.sec.gov/LATEST/search-index?q=...&forms=...` — undocumented full-text search JSON endpoint, useful for ad-hoc keyword sweeps; rate-limit aware.

**Filing cutoff times.** Submissions after 17:30 ET roll to next business day's index; ownership forms (3/4/5) after 22:00 ET roll. So a 22:30-ET-or-later cron captures the full prior business day.

Sources: [SEC Accessing EDGAR Data](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data), [SEC Sample EDGAR Header](https://www.sec.gov/edgar/searchedgar/sampleheader.htm), [SEC EDGAR APIs](https://www.sec.gov/search-filings/edgar-application-programming-interfaces), [SEC Rate Control Limits](https://www.sec.gov/filergroup/announcements-old/new-rate-control-limits).

---

## 2. Form Types — Signal-to-Noise Triage

Priority tiers derived from academic literature and practitioner consensus.

**TIER A — high alpha density, scout daily:**

- **8-K Item 4.02 (Non-Reliance / restatement).** Schroeder (SSRN 5118253, 2024) finds CARs of **-2.6% to -5.4%** around 4.02 disclosures, with revenue-recognition errors triggering 114% more severe reactions than net-income errors and uncertainty-laden language tripling severity. LLM value: parse the qualitative "scope of error" prose and detect hedging/uncertainty language (regex misses these).
- **8-K Item 5.02 (executive departure).** The only 8-K item that produces a statistically significant attention spike on filing day (Zhang/Da/Engelberg, *Accounting Review* 2022, "Who Pays Attention to SEC Form 8-K?"). LLM value: classify departure flavor — voluntary vs forced vs death vs "to pursue other opportunities" euphemism vs CFO-only-during-audit. The euphemism axis is exactly where LLMs beat regex.
- **8-K Item 1.01 (material definitive agreement / M&A).** Major M&A events; very high variance in price impact. LLM value: distinguish target vs acquirer, deal size relative to market cap, all-cash vs stock, breakup-fee asymmetries.
- **Form 4 (insider transactions).** Cohen-Malloy-Pomorski "Decoding Inside Information" (*JF* 2012): **opportunistic** trades earn ~82 bp/month abnormal vs ~0 for routine trades. The route to alpha is classification, not raw filing volume. LLM value: ingest historical Form 4 stream per insider and label routine-vs-opportunistic from temporal patterns; also detect 10b5-1 plan modifications and option-exercise-and-immediately-sell vs hold patterns.
- **Schedule 13D.** Activist disclosure. Brav/Jiang/Partnoy/Thomas-style event studies show ~3.4% market-adjusted returns around filing, with 10%+ excess returns over the following 18 months. LLM value: read the Item 4 ("Purpose of Transaction") narrative — activist intent vs passive-but-curious is a qualitative call.
- **NT-10K / NT-10Q.** Bartov/Defond/Konchitchki: 5-day CAR of **-1.96%** (NT-10K) and **-2.93%** (NT-10Q), with continued downward drift. Stronger negative signal when delay reason is "accounting issues." LLM value: classify the cited reason from the free-text explanation.

**TIER B — situationally interesting:**

- **Schedule 13G.** Passive 5%+ stake. ~1.6% market-adjusted return on filing. Worth flagging when filer is a known activist who normally files 13D (the "13G-from-an-activist" anomaly is itself a signal).
- **Form 144.** Notice of *proposed* insider sale. The arXiv 2602.17890 (2026) paper documents persistent negative drift, but with a 52% "opacity rate" because many proposed sales never execute. Useful as a *concentration* signal: cluster of 144s from multiple insiders at one issuer.
- **S-1 / S-3 / S-4.** Offering registrations. S-3 ATMs and shelf takedowns are dilution signals; S-4s are M&A. LLM value: extract use-of-proceeds, dilution math, and lockup language.
- **8-K Item 2.02 (results of operations).** Earnings release wrapper. Actual numbers usually beat the press release to the wire, so 8-K-2.02 timing is rarely the alpha — but the *guidance change* and *segment commentary* in the exhibit press release are. LLM value: extract guidance deltas vs prior quarter.

**TIER C — low priority / noisy:**

- **8-K Item 7.01 (Reg FD).** Heterogeneous content; mostly slide decks and conference-call transcripts. Worth scouting only when content is novel (LLM must triage).
- **8-K Item 8.01 (Other Events).** Catch-all; 80% noise (dividends, share-repurchase reaffirmations) but occasional buried gems (litigation updates, going-concern color). LLM is the only reasonable triage.
- **13F-HR.** 45-day lag. Aiken et al. (2013) and follow-ups show copycat alpha decays with ~4-month half-life; by filing time most signal is stale. Keep, but score low. Useful for cross-referencing operator's existing tickers.
- **Form SD (conflict minerals).** Almost pure noise for trading purposes. Skip.

Sources: [Cohen-Malloy-Pomorski Decoding Inside Information](https://www.nber.org/system/files/working_papers/w16454/w16454.pdf), [Cohen-Malloy-Nguyen Lazy Prices](https://www.nber.org/papers/w25084), [Schroeder 4.02 study](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=5118253), [Who Pays Attention to 8-K](https://www3.nd.edu/~zda/8k.pdf), [NT filings CLS Blue Sky](https://clsbluesky.law.columbia.edu/2017/11/27/how-missing-sec-filing-deadlines-affects-a-companys-stock-value/), [Form 144 arXiv 2602.17890](https://arxiv.org/abs/2602.17890), [13F decay analysis](https://www.exponential-tech.ai/post/13f-blind-spot).

---

## 3. LLM Extraction Prompt Design

**Model.** Llama 3.3 70B Instruct via Ollama. Native context: 128K tokens. Quantize Q4_K_M for ~40GB VRAM/RAM footprint on the GMK mini-PC; falls back to CPU+iGPU split if needed.

**Two-stage pipeline.**

1. **Triage (cheap).** Form-type-aware regex/heuristic stage extracts metadata (CIK, ticker, form type, item codes, exhibits inventory) and produces a compact "filing card" (≤2K tokens). Skips out-of-scope filings before any LLM call.
2. **Extraction (expensive).** Per-form prompt template + JSON schema submitted to Ollama with `format: <schema>` (Ollama's GBNF-grammar-constrained structured output, v0.5+). Temperature 0.0. Max 1 retry on schema-validation failure with a "your previous output was invalid: <reason>" repair turn.

**Anomaly schema (one record per filing):**
```json
{
  "accession_no": "string",
  "cik": "string",
  "ticker": "string|null",
  "form_type": "string",
  "filed_at": "ISO8601",
  "items": ["string"],
  "summary_one_line": "string (<=140 chars)",
  "key_facts": [{"fact":"string","quote":"string","exhibit":"string|null"}],
  "anomaly_score": "integer 0-100",
  "anomaly_axes": {
    "novelty": 0,
    "magnitude": 0,
    "tone_negative": 0,
    "language_change": 0,
    "insider_alignment": 0
  },
  "rationale": "string",
  "watchlist_overlap": ["TICKER"],
  "human_review_required": true
}
```

**Chunking strategy for 10-K-sized docs.** Snowflake's finance-RAG study (2026) and Databricks long-context benchmarks show *retrieval beats raw long-context* even on 70B models: 1,800-character chunks with global metadata header (company, filing date, form, item) prepended to each chunk, top-50 retrieval, recovers ~75% accuracy vs ~50-60% for unchunked stuffing. We'll:
- Section-aware chunk on EDGAR's natural item/section anchors (Item 1A Risk Factors, Item 7 MD&A, etc.)
- Run a "diff-vs-prior-filing" pass for 10-K/10-Q, hashing paragraphs and prompting the LLM only on changed paragraphs (this directly operationalizes Cohen-Malloy-Nguyen "Lazy Prices": the *changes* to risk factors and CEO/CFO discussion carried 188bp/month alpha).
- For 8-Ks (typically <20 pages) skip retrieval and pass full text.

Sources: [Snowflake finance RAG](https://www.snowflake.com/en/engineering-blog/impact-retrieval-chunking-finance-rag/), [Databricks long-context RAG](https://www.databricks.com/blog/long-context-rag-performance-llms), [Ollama Structured Outputs](https://ollama.com/blog/structured-outputs).

---

## 4. Academic / Practitioner Priors

The scout's design rests on five empirical anchors:

1. **Lazy Prices (Cohen-Malloy-Nguyen, *JF* 2020).** 10-K/10-Q text *changes* — particularly in risk factors and CEO/CFO discussion — predict ~22%/yr long-short alpha. Implication: diff against prior filing is mandatory; raw text without a diff baseline is leaving the largest documented EDGAR alpha on the table.
2. **Decoding Inside Information (Cohen-Malloy-Pomorski, *JF* 2012).** ~82bp/month from opportunistic Form 4 trades only. Implication: build per-insider history; never score a Form 4 in isolation.
3. **Who Pays Attention to 8-K? (Zhang et al., *Accounting Review* 2022).** Item 5.02 is the only 8-K item with a robust same-day attention spike. Implication: 5.02 is highest-priority real-time scout target.
4. **Restatement event studies (Schroeder 2024; Audit Analytics).** Item 4.02 produces -2.6% to -5.4% CARs with severity modulated by *language* (uncertainty hedging). Implication: language-feature extraction is where LLM beats keyword search.
5. **NT filings (Bartov-DeFond-Konchitchki).** -1.96% to -2.93% 5-day CAR plus continued drift. Implication: NT filings are bearish and the *reason narrative* is the LLM's job.

**Activist 13D literature** (Brav/Jiang/Partnoy/Thomas; 13D Activist Fund track records) supports treating 13D Item 4 narrative as a high-value LLM target.

---

## 5. Operational Design

**Cron schedule.** Daily at **23:00 ET** (after EDGAR's ~22:00 nightly index refresh completes). Secondary catch-up run at **04:00 ET** to pick up late index amendments and the bulk-zip refresh.

**Pipeline stages:**
1. **Fetch index** (`full-index/.../company.idx`), diff vs prior run -> list of new accession numbers.
2. **Filter to scope** (Tier A + Tier B forms).
3. **Download raw** to `data/research/sec_raw/{YYYY}/{MM}/{DD}/{accession}/` — keep every byte, every exhibit. This is the durable substrate for re-extraction as prompts improve.
4. **Triage** (regex/metadata).
5. **Diff-against-prior** for periodic filings (cache prior filing's section hashes in SQLite).
6. **LLM extract** -> JSON in `data/research/sec_extracted/{YYYY}/{MM}/{DD}/{accession}.json`.
7. **Score & route.** Threshold: `anomaly_score >= 70` OR `watchlist_overlap != []` -> webhook (Slack/Discord/Matrix). Below threshold: append to daily digest.
8. **Index** all extracted JSON into a local DuckDB for query.

**Caching.** Two layers: (a) raw filings on disk, never deleted; (b) SQLite kv with `(accession_no, prompt_hash) -> extraction_json` so prompt iteration doesn't re-hit the LLM unnecessarily. Re-extraction triggered by a prompt-version bump.

**Failure modes & mitigations:**
- *EDGAR 5xx / down.* Retry with exponential backoff (max 6 attempts over 30 min); on persistent failure, queue for next run and alert.
- *Rate-limit (403/429).* Half-rate, sleep 60s, resume.
- *70B OOM.* Per-filing memory monitor; on OOM, fall back to per-section chunked extraction, then merge.
- *Filing too large for context.* Force section-by-section retrieval mode; flag in metadata.
- *Malformed filings* (binary PDFs, SGML quirks). Extractor wraps every parse in try/except; failures emit a placeholder JSON with `extract_status: "failed"` and the filing stays in the raw cache for manual triage.
- *Webhook outage.* Alert queue persists to disk; replays on next success.

---

## 6. Test Fixture Strategy

**No-network unit tests.** All tests use canned fixtures under `tests/fixtures/sec/`. The scraper layer takes a pluggable HTTP client; tests inject a fake that maps URLs to fixture paths.

**Canonical fixtures to ship** (one each, anonymized only if accession is confidential — these are public so use real ones):
- `8k_5.02_voluntary.html` — clean voluntary CFO retirement (low-anomaly baseline).
- `8k_5.02_forced.html` — euphemism-heavy forced departure ("by mutual agreement, effective immediately").
- `8k_4.02_restatement.html` — non-reliance with revenue-recognition language.
- `8k_1.01_merger.html` — mid-cap acquisition agreement.
- `8k_2.02_earnings.html` — results of operations with guidance change in exhibit 99.1.
- `form4_routine.xml` — monthly 10b5-1 sale.
- `form4_opportunistic.xml` — large non-routine purchase.
- `13d_activist.txt` — Item 4 with explicit activist language.
- `13g_passive.txt` — vanilla index-fund 5% threshold.
- `nt10k_accounting.html` — late filing citing accounting reasons.
- `s3_atm.html` — at-the-market shelf takedown.
- `10k_diff_pair/{prior,current}.html` — for testing the Lazy-Prices diff path.
- `daily_index_sample.idx` — full-index file with ~30 mixed entries.

**Test layers:**
1. **Index parser** — given fixture `master.idx`, produces the right (CIK, form, accession) tuples.
2. **Form-type router** — fixture filings dispatch to the correct extractor.
3. **Diff engine** — golden test on the 10-K pair.
4. **Schema validator** — every fixture's expected extraction JSON is committed; deviations fail tests.
5. **LLM mock** — Ollama client wrapped in a `Protocol`; tests inject a recorded-response fake. A separate slow-tagged integration test runs against real Ollama for sanity.

---

## 7. Known Gotchas / Tripwires

- **Shell-company 8-K spam.** Sub-$50M-cap issuers (especially China-domiciled and biotech micro-caps) flood 8-K Item 8.01. Mitigation: market-cap and average-volume filter on the watchlist; below threshold, skip LLM and emit only a digest line.
- **8-K/A amendments.** Amended 8-Ks (form `8-K/A`) often add the financial statements that were "to be filed by amendment" in the original 1.01 or 2.01. Don't dedupe on accession — both filings are real events. But do link them.
- **Form 4 amendments (4/A).** Frequently fix typos, not events; suppress unless materially changes share counts.
- **Filing-of-filing paradox.** Some 8-Ks attach a separately-filed press release as Exhibit 99.1 that itself was filed earlier (Reg FD pre-disclosure). Don't double-count the news event.
- **Holiday/weekend gaps.** EDGAR doesn't publish indexes on federal holidays. Cron must tolerate empty indexes, not error.
- **DST and "ET" ambiguity.** EDGAR documentation says "ET"; treat as America/New_York (DST-aware), not fixed UTC offset. Schedule cron in TZ-aware fashion.
- **Bulk filers (insurance/REIT).** A single REIT can file 50+ Form 4s in an hour; rate-limit budget gets eaten. Pre-batch by CIK.
- **Inline XBRL / iXBRL.** Modern filings embed XBRL inline. Strip XBRL tags before LLM extraction or noise dominates the context.
- **Exhibits-only filings.** Some 8-Ks are "Item 9.01 — Financial Statements and Exhibits" with the news in Exhibit 99.1; the 8-K body is boilerplate. Always pull and parse 99.1.
- **CIK ≠ ticker.** A CIK can have multiple tickers and listings; ticker mapping should come from `company_tickers.json` (refreshed daily) and be treated as best-effort.
- **Confidential treatment requests.** Some agreements file Item 1.01 with the actual exhibit redacted or omitted. LLM should detect "[***]" / "[REDACTED]" patterns and lower confidence.
- **PIPE / reverse-merger pump patterns.** Sequence of S-1 + 8-K 8.01 + Form 4 buys from CEO inside 14 days at micro-caps — pump signature, not alpha. Detect the pattern, suppress.

---

## Open Questions for Operator

1. Watchlist source of truth — does Sibyl already have a tickers table to overlap against?
2. Alert channel preference (Slack/Discord/Matrix)?
3. Acceptable daily LLM cost in wall-clock time (a 70B Q4 on GMK at ~10 tok/s implies ~30-90s per non-trivial filing; on a 200-filing day that's 1.5-5 hours)?
4. Retention policy for `sec_raw/` — disk grows ~5-10 GB/month uncompressed.

---

**Sources cited:**
- [SEC.gov — Accessing EDGAR Data](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)
- [SEC.gov — Sample EDGAR Header](https://www.sec.gov/edgar/searchedgar/sampleheader.htm)
- [SEC.gov — EDGAR APIs](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)
- [SEC.gov — New Rate Control Limits](https://www.sec.gov/filergroup/announcements-old/new-rate-control-limits)
- [Cohen, Malloy, Nguyen — Lazy Prices (NBER w25084)](https://www.nber.org/papers/w25084)
- [Cohen, Malloy, Pomorski — Decoding Inside Information (NBER w16454)](https://www.nber.org/system/files/working_papers/w16454/w16454.pdf)
- [Zhang et al. — Who Pays Attention to SEC Form 8-K?](https://www3.nd.edu/~zda/8k.pdf)
- [Schroeder — Effects of Non-Reliance Disclosures (SSRN 5118253)](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=5118253)
- [CLS Blue Sky — How Missing SEC Filing Deadlines Affects Stock Value](https://clsbluesky.law.columbia.edu/2017/11/27/how-missing-sec-filing-deadlines-affects-a-companys-stock-value/)
- [Form 144 Information Dynamics (arXiv 2602.17890)](https://arxiv.org/abs/2602.17890)
- [Snowflake — Long-Context Isn't All You Need (Finance RAG)](https://www.snowflake.com/en/engineering-blog/impact-retrieval-chunking-finance-rag/)
- [Databricks — Long Context RAG Performance of LLMs](https://www.databricks.com/blog/long-context-rag-performance-llms)
- [Ollama — Structured Outputs](https://ollama.com/blog/structured-outputs)
- [Columbia Law Review — 13G/13D Empirical Inquiry](https://www.columbialawreview.org/content/a-little-letter-a-big-difference-an-empirical-inquiry-into-possible-misuse-of-schedule-13g13d-filings/)
- [Exponential Tech — 13F Blind Spot](https://www.exponential-tech.ai/post/13f-blind-spot)
