(** Volatility surface arbitrage strategy — stub.

    Phase 4: buy underpriced vol, sell overpriced vol relative to
    fitted SVI surface. Integrates with Sibyl's ML signals (regime
    detection, CUSUM breaks, sentiment) via IPC bridge.

    Strategy:
    1. Fit SVI surface to current options chain
    2. Identify options with IV significantly above/below SVI fair value
    3. Trade mean reversion of IV to fitted surface
    4. Delta-hedge to isolate vol exposure *)

let name = "vol_arb"

(* Phase 4 implementation *)
let _ = name
