(** Main trading loop — stub.

    Phase 2: async event loop using Jane Street Async.
    Orchestrates: market data → strategy → risk check → execution.

    Architecture mirrors Sibyl's LiveTrader.run():
    1. Poll market data (or receive via WebSocket)
    2. Feed to active strategy → signals
    3. Risk-check each signal through 6-layer hierarchy
    4. Execute approved signals via exchange client
    5. Update positions, Greeks, P&L *)

let name = "trader"

(* Phase 2 implementation *)
let _ = name
