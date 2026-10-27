# The crypto recorder's own discovery pages around the 2026-10-26 roll race

Each `*.json.gz` is ONE `GET /trade-api/v2/markets?series_ticker=<S>&status=open&limit=200`
response body exactly as the venue sent it (gzip of the raw bytes, `mtime=0`), as the crypto
order-book recorder stored it: a parquet row with `kind="discovery"`, `type="markets_page"`,
`ticker=<series>`, `raw=<the body bytes>`.

Source (read-only copy, no venue request made for these fixtures): gmk
`/home/sibyl/sibyl/data/crypto_forward/kalshi_book/2026-10-26/<file>.parquet`. The file name's
first six digits are the UTC HHMMSS the parquet file was opened; the page's own instant is its
`recv_ns`.

| fixture | parquet file | series | page | recv_ns (UTC) | bytes | sha256 of the raw bytes |
|---|---|---|---|---|---|---|
| 005830_KXBTC_p1.json.gz | 005830_1038994_143.parquet | KXBTC | 1 | 1792976430170372437 (01:00:30.170) | 390170 | 692fedb01e7531eeb4d959d76cffb0a7c8d1cdd9f336031a22f685d3817de553 |
| 005830_KXBTC_p2.json.gz | 005830_1038994_143.parquet | KXBTC | 2 | 1792976431047075543 (01:00:31.047) | 230310 | 9c3798ee60753e461cb17b8f55f265ab28e010c87aefb842791169947f501d6a |
| 005830_KXETH_p1.json.gz | 005830_1038994_143.parquet | KXETH | 1 | 1792976432050677187 (01:00:32.050) | 389726 | 4d31aa63b6427fd66d298271181161a6559edf031d8475923d154952a536e490 |
| 005830_KXETH_p2.json.gz | 005830_1038994_143.parquet | KXETH | 2 | 1792976433056539605 (01:00:33.056) | 370255 | 2b10385c5a11ecdeb2c10cad7ee441cbf909c3e120cd24873f0269c038c9b714 |
| 015831_KXBTC_p1.json.gz | 015831_1038994_155.parquet | KXBTC | 1 | 1792980030227512281 (02:00:30.227) | 390346 | fc41482fd93d52ed0657f003a52ff0f6e379f3cfe3a7cd8edae42a812d2fa245 |
| 015831_KXBTC_p2.json.gz | 015831_1038994_155.parquet | KXBTC | 2 | 1792980031050690012 (02:00:31.050) | 97587 | aa4d84de4828f5aaf4c9db290d06eab490aad1ba5aa902bc9d8aca37147b5a8c |
| 015831_KXETH_p1.json.gz | 015831_1038994_155.parquet | KXETH | 1 | 1792980032056895990 (02:00:32.056) | 389742 | 08a91c411ce5527532dd5703cdf52c6f75e2538ad2fcd1a3df5094d8267dd02c |
| 015831_KXETH_p2.json.gz | 015831_1038994_155.parquet | KXETH | 2 | 1792980033059171740 (02:00:33.059) | 370249 | d734995b8517a66f017deb511997b448b0966f88ecfaf6ea2263a670299f27f5 |
| 055833_KXETH_p1.json.gz | 055833_1038994_203.parquet | KXETH | 1 | 1792994430173449586 (06:00:30.173) | 389456 | c7be1f97126089f464a34679d1ceac6dd4883bc95efdf9bf6172d57902fce561 |
| 055833_KXETH_p2.json.gz | 055833_1038994_203.parquet | KXETH | 2 | 1792994431045479190 (06:00:31.045) | 175001 | eeb9ddf074576fe7a9fdfcb2e670e982ecbbf36dd5c448089cf19609defcc051 |

What the pages hold (per discovery; every status value in all 11 copied files is `active`
(1,708 rungs) or `closed` (320 rungs)):

- 01:00:30 KXBTC: KXBTC-26OCT2522 188 active (120 + 68 over the two pages), close 02:00:00Z;
  KXBTC-26OCT2617 80 active; KXBTC-26OCT3017 50 active.
- 01:00:32 KXETH: KXETH-26OCT2522 300 active, close 02:00:00Z; KXETH-26OCT2617 40;
  KXETH-26OCT3017 50.
- 02:00:30 KXBTC (30 s after KXBTC-26OCT2522's close): the status=open listing still returns
  120 rungs of KXBTC-26OCT2522, every one `status: "closed"`, close 02:00:00Z, its lower rungs
  already gone (the logged "gap: the less tail ends below 71200, the first band starts
  78000"); KXBTC-26OCT2523 is not listed yet. KXBTC-26OCT2617 80 and KXBTC-26OCT3017 50 active.
- 02:00:32 KXETH: already rolled (KXETH-26OCT2523 300 active).
- 06:00:30 KXETH: KXETH-26OCT2602 200 rungs, all `closed`, close 06:00:00Z (the logged "gap:
  the less tail ends below 1555, the first band starts 2055"); the next hourly not listed yet.

DERIVED fixtures (built in the tests from these real bytes, never stored): a genuine gap (one
ACTIVE between rung of the 01:00:30 KXBTC-26OCT2522 ladder deleted), a MIXED event (one rung's
status changed), and the real pages evaluated at another instant (the 01:00:30 pages at the
exact close instant, the 02:00:30 pages before the close). Each test says which.
