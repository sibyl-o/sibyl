# Evidence: Kalshi keeps settled markets in an archive (2026-09-30)

The fetches behind ADR-026 Erratum 2026-09-30 and ADR-031 Erratum 2026-09-30. Every request was a plain
`GET` with **no credentials**: the only headers sent were `Host` and `User-agent` (Python `urllib`), with no
`Authorization` header. Each response body was saved and hashed (sha256 of the exact bytes received).

## What this shows, and what it does not

- **Shown:** the archive endpoint `GET /trade-api/v2/historical/markets` returned every market sampled here, each
  with `status` `finalized`, a `result` and a `settlement_ts`, including markets the LIVE endpoint
  (`/trade-api/v2/markets`) answers 404 for. The archive's own cutoff (`GET /historical/cutoff`) says which
  settlements it holds; later ones are still on the live endpoint.
- **Not every archived market has an `expiration_value`:** 14,418 of 18,720 weather markets in the walk below
  carry a non-empty one.
- **Not shown, and not claimed:** quote or order-book history. The archive holds each market's final state. Whether
  the venue keeps price history for archived markets was not checked.

## Point requests (all at 2026-09-30T01:36:00Z)

| Request | HTTP | sha256 of the body | Key fields |
|---|---|---|---|
| `GET /markets/KXHIGHCHI-26JUL15-T96` | 404 | `dea78f843e46c45482b84c9d9db6d16b10a294376e65bcf67a43484f071428c1` | `not_found` |
| `GET /markets?event_ticker=KXHIGHCHI-26JUL15` | 200 | `50699ea1db13415ea46ec367dcfa58decd9660083271c5dc061561f38337fbac` | 0 markets |
| `GET /historical/markets/KXHIGHCHI-26JUL15-T96` | 200 | `1c5869fd31eaa1b1296d849749e2fe6864ce7a87945e1aba09eab124a1852cd3` | `finalized`, `result` `yes`, `expiration_value` `95.00`, `settlement_ts` 2026-07-16T12:01:02.556446Z |
| `GET /historical/markets?event_ticker=KXHIGHCHI-26JUL15` | 200 | `4e08b7560521eacfc33e2d585e1b08b94c8bfbb01e80175a5dfa381d79a6d920` | 6 markets: `T96` finalized yes, `T103` finalized no, `B98.5` finalized no, `B96.5` finalized no, `B102.5` finalized no, `B100.5` finalized no |
| `GET /markets?event_ticker=KXHIGHCHI-26SEP20` | 200 | `3c9516366830cc680de25f9e7a8bdeba8cdc3961faacb481a363c08ee5de682c` | 6 markets: `B71.5` finalized no, `T69` finalized no, `B75.5` finalized no, `T76` finalized no, `B73.5` finalized no, `B69.5` finalized yes |
| `GET /historical/cutoff` | 200 | `7fae17e75608f410aed8a27c4490caf85d689f5b6eab495739a55ea394eea447` | `market_settled_ts` 2026-07-31T00:00:00Z |
| `GET /markets/KXNFLPASSYDS-25DEC14LACKC-LACJHERBERT10-175` | 404 | `dea78f843e46c45482b84c9d9db6d16b10a294376e65bcf67a43484f071428c1` | `not_found` |
| `GET /historical/markets/KXNFLPASSYDS-25DEC14LACKC-LACJHERBERT10-175` | 200 | `514ee094d89c3d13a71aa234d4353240aac7d51ddda3699cadc50124b393d4b2` | `finalized`, `result` `yes`, `expiration_value` (empty), `settlement_ts` 2025-12-14T22:33:31.130693Z |

## The weather archive, walked (2026-09-30T01:35:18Z .. 2026-09-30T01:35:33Z)

`GET /trade-api/v2/historical/markets?series_ticker=<S>&limit=1000[&cursor=<c>]` for `<S>` in KXHIGHCHI, KXHIGHDEN,
KXHIGHLAX, KXHIGHMIA, KXHIGHNY, following every cursor: 36 pages, all HTTP 200 (True).

- Markets returned, deduplicated by ticker: 32,733. KX-era (ticker starts `KX`): **18,720 markets in 3,120 events**, closing 2024-10-25T03:59:00Z → 2026-07-30T07:59:00Z.
- `status`: `finalized` 18,720.
- `result`: `no` 15,599, `scalar` 2, `yes` 3,119; every KX market has one of yes / no / scalar (18,720).
- `settlement_ts` present on 18,720; a non-empty `expiration_value` on 14,418.

Page hashes (sha256 of each body, in fetch order):

| Series | Page | Fetched | sha256 |
|---|---|---|---|
| KXHIGHCHI | 1 | 2026-09-30T01:35:18Z | `a354b1d4705551793a4a35480085d0d1b70b538b027ab68db57d9acc28639bdf` |
| KXHIGHCHI | 2 | 2026-09-30T01:35:19Z | `45ea8d45bc9fbedf352c1082de3cb923aac01b2b0c629a2a4471153d48f72d98` |
| KXHIGHCHI | 3 | 2026-09-30T01:35:19Z | `027c15b64d3f432f2a1f9353602e331ec6f93f7434ec90fc9ba75501122af35d` |
| KXHIGHCHI | 4 | 2026-09-30T01:35:20Z | `14173839a7c297228a0696dc285ae379888efa0e66e252f1a70b639f97222a75` |
| KXHIGHCHI | 5 | 2026-09-30T01:35:20Z | `a972b03c762ac3c834784776e3be27f52737c39d9599c52223cafef36c4a5c44` |
| KXHIGHCHI | 6 | 2026-09-30T01:35:21Z | `8e148336f7aab31a900e39172b6b12be36b06e4803171e6c8203fb79783d0a2f` |
| KXHIGHCHI | 7 | 2026-09-30T01:35:21Z | `3c5538d4aed51903526a7b1629221900c8e8d6cdffc2a344c9f6585140bf32da` |
| KXHIGHCHI | 8 | 2026-09-30T01:35:22Z | `fb621a5e3634593324d6a386ddb37804d1ce1ed45b8beec2361432b9b5fd1f89` |
| KXHIGHCHI | 9 | 2026-09-30T01:35:22Z | `eae021830ef3f8b7310568696fdff248ff59b2af64e50fe1480b4ac1c6318a32` |
| KXHIGHCHI | 10 | 2026-09-30T01:35:23Z | `ff537b5732889a7de1f3f9960e9b89246cc33e1ac6bc1a48761638559dbbc221` |
| KXHIGHDEN | 1 | 2026-09-30T01:35:23Z | `ba84d2801a416c2ac97970a8adea70f46a775d564e1fdc657d97c7151aa25731` |
| KXHIGHDEN | 2 | 2026-09-30T01:35:24Z | `fca5a78d9d974d54328480a7fabbd5ec9f6863988200fd7a28f5cb3f041e6e2c` |
| KXHIGHDEN | 3 | 2026-09-30T01:35:24Z | `85d7ba3ac6910bceb9f61df7ec5bdda0e046e1918598b02cdb44bcfe55948224` |
| KXHIGHDEN | 4 | 2026-09-30T01:35:24Z | `c96d59a61bd3465d51c497218e7971ea662889ddb7bdae1865b542af2003f144` |
| KXHIGHLAX | 1 | 2026-09-30T01:35:25Z | `46135b91a50d9a1b39c473e183cdf95a029812ee3d9a9c61e5515a2d1f57c224` |
| KXHIGHLAX | 2 | 2026-09-30T01:35:25Z | `8f02546712af46cf811eddf042da0979567e08c6c7a4a53cc1339bf988df3e0d` |
| KXHIGHLAX | 3 | 2026-09-30T01:35:26Z | `2c8b78e74096a9ca67ac7f5153712c369ff6e956886a1d2b6c56c35e30d4c5ae` |
| KXHIGHLAX | 4 | 2026-09-30T01:35:26Z | `322e32e407190ccfe34f9391a93df5ebf45b796dd73dca92c0f28aee7cc59ce0` |
| KXHIGHMIA | 1 | 2026-09-30T01:35:26Z | `e4fd81b69c4227b9f8d000cb5ba66c678bad0c4e53d8da690acd4f9eff8db45c` |
| KXHIGHMIA | 2 | 2026-09-30T01:35:27Z | `f48f44af83951e34e368fcc169135806bccd0f30e11292a51d94812dbbfe2fc4` |
| KXHIGHMIA | 3 | 2026-09-30T01:35:27Z | `c3343f9a9402871407c47e2325fbb7eb9e4409d898665b0ba165be6e5992a8aa` |
| KXHIGHMIA | 4 | 2026-09-30T01:35:28Z | `f4743f09ed0b89fa9e3ce35c15d1140a22c487a50e3c2125dc0180792d891b6d` |
| KXHIGHMIA | 5 | 2026-09-30T01:35:28Z | `9140a8f6c7c83a8a8a38bab0832679e72d87c482e53fafdb35a1f578eedf8b9e` |
| KXHIGHMIA | 6 | 2026-09-30T01:35:29Z | `1fcc2facf69940934c14178e8992eb97906cc536478fb0df8e566131ea4a2bfd` |
| KXHIGHMIA | 7 | 2026-09-30T01:35:29Z | `0a36b95478b2573d7687accc91af9a968a6e3bd76fa6f44049112e31b6f5e833` |
| KXHIGHMIA | 8 | 2026-09-30T01:35:29Z | `7488e96c90b3c35471ef3d030d43f0f1de70dda11157eab9942115d1cb71bb00` |
| KXHIGHNY | 1 | 2026-09-30T01:35:30Z | `6863d77cb859cd256e3666c4a67acd04a8a40c172fa72bd332cbd7a728b7e0c3` |
| KXHIGHNY | 2 | 2026-09-30T01:35:30Z | `e8829ab55e6882339293ee127f998adef05eb10963ba576773bb22262964292e` |
| KXHIGHNY | 3 | 2026-09-30T01:35:30Z | `885a83ed34925d9eff4f43da1e2d57d802fa8a441827405fb1680493563a8cf4` |
| KXHIGHNY | 4 | 2026-09-30T01:35:31Z | `db44bfc8dd3b3a4e6ef62305e0af5134a67b56fc583014daf9b788f29796c7fd` |
| KXHIGHNY | 5 | 2026-09-30T01:35:31Z | `5179c71e2eed094087d427fd608a8fd3913c3a8355ac352bc1b133ebf3a96de8` |
| KXHIGHNY | 6 | 2026-09-30T01:35:32Z | `e66d0bb505f3dbc11136f872885b414f6f7125c44cb90ff64013e73da95b201e` |
| KXHIGHNY | 7 | 2026-09-30T01:35:32Z | `50185dc03143d64e45153e364cdb28357757aec49baa879c0c169465bd412c28` |
| KXHIGHNY | 8 | 2026-09-30T01:35:33Z | `91ca1ab7b32c7db08d062137ab4a921b20dafb62332719605cd268379afe8cf1` |
| KXHIGHNY | 9 | 2026-09-30T01:35:33Z | `0073ff547e8a86183cefc073d52070999c95c9dd55f861d5a66d7abd5bb3a321` |
| KXHIGHNY | 10 | 2026-09-30T01:35:33Z | `86c6ef59dbbe6f581aa6bc76bf5e334779edcf62134e71f4cd13c47366d34e00` |

## Reproduce

```
curl -sS https://api.elections.kalshi.com/trade-api/v2/historical/markets/KXHIGHCHI-26JUL15-T96
curl -sS https://api.elections.kalshi.com/trade-api/v2/markets/KXHIGHCHI-26JUL15-T96        # 404
curl -sS https://api.elections.kalshi.com/trade-api/v2/historical/cutoff
```
A later fetch can differ: the cutoff moves, and a hash covers the exact bytes of one response.
