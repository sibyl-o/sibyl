# ADR-020: Minimal Defensible Equities Live-Routing Path

**Date:** 2026-06-20
**Status:** Proposed
**Builds on:** ADR-004 §7 (per-domain shadow→live promotion gate), ADR-002 (Festina operating discipline), ADR-005 (autonomous learning; PROMOTE asymmetry — paper→shadow autonomous, shadow→live operator-gated)

## Context

Sibyl's entire production surface trades **paper**. The analysis behind the 2026-06-20 performance-levers work established that the **binding constraint on earning anything is the deployment leg** — not alpha, not sizing, not cost. Every upstream improvement (a better model, conviction sizing, net-of-cost attribution) moves **$0 of realized return** until a real order routes to a live venue. This ADR scopes the *minimal defensible* path to the first live equities order, grounded in a first-hand map of the current code.

### What is actually true today (grounded, not assumed)

A four-dimension code audit (routing / gate / safety / capital) found that the common "we can't go live yet" framing is **imprecise**. The reality:

1. **The live equities order path already exists.** `sibyl festina execute --live --i-mean-it` constructs a real-money Public.com client (`_make_broker_client` else-branch, `festina_cli.py:919` → `PublicClient(PublicAuth.from_env())`) and places real orders (`festina_cli.py:1263`, `PublicClient.place_order` delegates to the official SDK and raises real broker errors). Going live for equities requires **no new code** — it is one CLI command against a funded account.

2. **"No live-routing signal is wired" refers to the *autonomous* gate, not the manual path.** The comments at `models_cli.py:319` and `paper_soak.py:154-160` are precise: `sibyl model promote-from-shadow` only (a) records a `PROMOTION_APPROVAL` chat-action and (b) optionally flips a registry **label** `shadow_production→production`. **Nothing reads that approval to route an order.** The Festina broker choice is driven *solely* by the static `--paper` flag in `deploy/systemd-user/sibyl-festina-execute.service:42`. Promotion is a label with no order-path consumer.

3. **The §7 gate is decorative.** `paper_soak._verdict()` (`paper_soak.py:94-133`) mechanically computes the ADR-004 §7 criteria (4-week soak, 100+ settlements, reconciliation, operator approval), but `is_live` is **hardcoded `False`** (`paper_soak.py:160`), so the verdict can never be `LIVE`, and **no execution-path code reads it**. An operator could record an approval and wrongly believe equities is live-gated.

4. **The safety stack does not run on the Festina order path.** The canonical 6-layer `RiskManager` (KillSwitch→PositionLimits→VPIN→Liquidity→FeatureHealth→CVaR→DriftGate), the `KillSwitch` consult, the reconciliation loop, and `TradeApprovalGate` all live **inside `LiveTrader`** — which Festina does **not** use. The Festina path has only `FestinaRiskGate` (max-orders / cash-headroom), and even its drawdown layer is **inert** (`current_drawdown_pct=0.0` hardcoded, `festina_cli.py:1109`). The equities measurement harness `equities_value.py` places **zero** broker orders (an internal JSON ledger), so it has 0 RiskManager refs by design.

5. **The only live guardrails today are a CLI prompt and a dangerous default.** `--live` is gated by `--i-mean-it` + an interactive `typer.confirm` y/N (`festina_cli.py:787-805`) and `PublicAuth.from_env()` raising on missing creds. But `--capital` defaults to **$100k** and `--closeout-outside` defaults to **True** (would liquidate every non-Festina position in the live account). A forgotten `--capital` or `--additive` on a live invocation is a real-money accident.

**Summary:** going live is *easy and dangerous* today (one command, blast radius bounded only by a prompt), while the autonomous promotion gate is *safe but decorative* (computes everything, controls nothing). The work is to make the gate a real interlock and the safety stack real **before** any automated live routing — while allowing a tiny, fully-manual first step now.

## Decision

Adopt a **three-phase** path. Each phase is independently shippable and the order is load-bearing: no automated live routing until the Phase-1 interlocks exist.

### Phase 0 — One manual, bounded live order (zero code)

The smallest defensible live step, available today against a funded Public.com account:

```
sibyl festina execute --live --i-mean-it \
  --capital 500 --max-position 0.10 --max-positions 5 \
  --additive --min-trade 50
```

- `--capital 500` (not the $100k default) hard-bounds total exposure to ~$500.
- `--max-position 0.10` + `--max-positions 5` → any single name ≤ ~$50.
- `--additive` is **mandatory** — without it `--closeout-outside` liquidates the rest of the account.
- Keep `FestinaRiskGate` on (do **not** pass `--skip-gate`).

This routes one real order through the existing, unmodified path. It is operator-driven, capital-bounded, and reversible. It is **not** automation — the cron stays `--paper`.

### Phase 1 — Make the gate an interlock and the safety stack real (the actual work)

Five gaps, each a small, testable change, all required before flipping the cron to live:

- **A. §7 interlock (the literal missing "live-routing signal").** At the order boundary, refuse a live order for a domain unless `PaperSoakProgress().report_one(domain).gate_verdict == 'LIVE'`. This reads the recorded approval + measurable gates and converts the label into a control. Requires deriving `is_live` from `approval_status=='approved' AND all measurable gates green` (replacing the hardcoded `False` at `paper_soak.py:160`).
- **B. KillSwitch consult.** `FestinaRiskGate` must read durable halt state (PG `sibyl_events` active `reconciliation_escalation`/manual halt, or a `KillSwitch` from persisted state) and refuse to place when tripped — doing what its docstring already claims. Today a fleet-wide halt does **not** stop a live Festina order.
- **C. Real drawdown gate.** Inject a `DrawdownMonitor` seeded from live Public equity history so `--halt-drawdown` reads true equity instead of the hardcoded `0.0`. This is the only loss circuit-breaker on the path.
- **D. Safe capital default.** Live mode must require an explicit small `--capital` (reject the $100k default when `--live`), and `--additive` should default True under `--live`. Blast radius becomes a bounded system property, not a flag the operator must remember.
- **E. Non-interactive async confirmation.** The oneshot systemd unit has no TTY for `typer.confirm`. A cron-live flip must route confirmation through the existing `TradeApprovalGate` / chat-action Telegram substrate (fail-closed on deny/timeout), **never** by silently dropping the prompt.

### Phase 2 — Autonomous interlock (defer until Phase 1 soaks)

Wire `--auto-route`: the execute path derives paper-vs-live from the per-domain soak verdict (Phase-1 A) instead of a static flag, so a domain that passes §7 + operator approval routes live automatically, and one that regresses falls back to paper. This is the ADR-005 PROMOTE asymmetry made executable. **Not** in scope until Phase-1 interlocks have soaked on the manual path.

### Equities §7 readiness (a precondition, not assumed)

Phase 0 is operator-judgment-bounded and does not require §7. Phase 1+ does. Equities' actual §7 status must be measured before relying on the interlock: the 3-week Festina dormancy (book placed 0 orders, since fixed #996/#998) likely interrupted the "4 weeks of settlement events without kill-switch trips" clock, and the 2026-06-20 γ-backtest surfaced **negative composite excess vs SPY** over the recent window (contaminated by dormancy, but unresolved). The interlock (Phase-1 A) makes this self-enforcing: equities will not route live until the measurable gates are genuinely green.

## Consequences

- **A tiny live equities position becomes defensible now** (Phase 0) — bounded by `--capital`, reversible, fully manual. This is the first dollar of realized return the whole funnel points at.
- **Automated live routing is blocked behind 5 concrete, small interlocks** (Phase 1) — each closes a documented "looks-protected-but-isn't" trap (decorative gate, inert drawdown, missing KillSwitch consult, $100k default, no async confirm).
- **The "promotion is a label" gap is closed by one read** at the order boundary (Phase-1 A) — the single most leveraged change.
- **Risk if ignored:** the status quo is the dangerous combination — a one-command live path whose only guardrail is a prompt and a $100k default, beside a gate that an operator could reasonably believe protects them. The asymmetry (easy+dangerous vs safe+decorative) is itself the hazard this ADR resolves.

### What stays out of scope

- Multi-domain live routing (non-equities) — each domain re-runs §7 independently.
- Larger capital allocation — Phase 0/1 are deliberately sub-$1k; scaling is a separate decision after a live soak.
- The futures sleeve — already correctly clamped to 0 by the efficacy gate (#1020); live futures is gated on its own PSR, not this ADR.

## References

- Routing/gate/safety/capital map: 2026-06-20 deployment-leg grounding (4-agent audit).
- `cli/festina_cli.py` (execute path, `_make_broker_client`, `FestinaRiskGate`), `monitoring/paper_soak.py` (`_verdict`, hardcoded `is_live`), `cli/models_cli.py` (`promote-from-shadow`), `execution/live_trader.py` (the safety stack Festina bypasses), `deploy/systemd-user/sibyl-festina-execute.service` (static `--paper`).
- ADR-004 §7 promotion criteria; ADR-002 Festina discipline; ADR-005 PROMOTE asymmetry.
