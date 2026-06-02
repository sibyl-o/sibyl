# MEMORY.md — Sibyl's curated long-term memory

_Curated wisdom, not raw logs. Daily notes go in `memory/YYYY-MM-DD.md`._
_See AGENTS.md for the read/write protocol._

## Persistent context

- **Deep hedger cross-domain rollout (ADR-012, formerly ADR-006, 2026-05-25)**: Unfroze the
  dormant OCaml `Deep_hedger` NN substrate behind a programmatic deploy gate
  that mirrors ADR-005 §5 (≥5 DL experts + ≥100 settlement ticks/3 domains +
  staged NN CVaR₉₅ beats analytical). New `src/sibyl/trading/hedging/` package:
  `heston_calibrator` (per-underlying seed from live `vol_term.json` +
  realized vol), `hedger_gate` (fail-closed), `promote` (staging→prod), and
  `policy_inference` (NumPy twin of OCaml `Nn_inference`, **tanh-terminal**
  parity — do NOT feed it the identity-terminal SBDH binary). Per-underlying
  policies (BTC/ETH/SPY/ES) train via `scripts/run_deep_hedger_cycle.py`,
  scheduled by `sibyl-deep-hedger-train.timer`. **No-regression invariant**:
  the gate is enforced by *file presence* — until promotion writes
  `models/deep_hedge/<U>/hedge_weights.json`, `Nn_inference.load` errors →
  analytical fallback, so shipping with the gate held changes zero production
  behavior. OCaml hosts crypto + equity-overlay books
  (`paper_{deep_hedger,eth_hedger,equity_overlay_hedger}.toml`); Python
  `EquityIndexBetaHedge` optionally modulates the ES beta overlay
  (under-rebalance only, never overhedge/flip sign). Registry still shows 0 DL
  experts → gate holds today. `SIBYL_DEEP_HEDGER_BYPASS_GATE=1` for offline.
  Five follow-on plug-ins (same session): shared §5 gate
  (`learning/adr005_gate.py`) reused by the deferred PPO agent
  (`execution/rl_deploy_gate.py`, wired into `sibyl rl-train`); registry
  registration (`registry_sync.py`); dashboard `/api/portal/deep-hedger`
  (`status.py`); OCaml `options_composite` SPY hedge sleeve behind
  `SIBYL_COMPOSITE_DEEP_HEDGE=1` (off by default); and `MarketMaker.policy_path`
  learned skew (`max_skew_boost`, off by default). **OCaml caveat**: the
  `main.ml` composite edit is compile-unverified (no toolchain in web env) —
  CI / `just pre-push` `dune build` must pass before merge; the new path is
  env-gated off so the default composite is unchanged.

- **2026-05-24 consolidation (8 PRs)**: Web-orchestrated multi-phase cleanup
  in response to operator-day-end ask. PRs #364-#371 cover: (1) v8c pipeline
  rot diagnostic CLI, (2) parallel-session 4× stress test, (3) memory-pressure
  probe + 5 MemoryMax drop-ins, (4) settlement→lessons writeback subscriber,
  (5) horizon alignment scoring (Phase 2A), (6) lead-time signal extractor
  (Phase 2B — $MU pattern feature), (7) Festina long-horizon verdict override
  (Phase 2C — MU pattern decision closure), (8) cross-domain Bayesian prior
  sharing registry. All net-additive: every behavior change gated by a config
  knob defaulting to off. Operator drives merges + gmk deploys.
  Plan: `~/.claude/plans/system-reminder-you-re-running-in-stateful-diffie.md`.

- **Stale auto-issue gotcha (2026-05-15)**: GH issue #49 was filed by the
  cloud-side validator `trig_01KEfLNnJx6wupJwp76D7nFu` looking for
  `models/equities_v8_levers_2026-05-02/metadata.json`. The retrain ran on
  gmk 2026-05-02 (PID 3151939) and degraded all 3 metrics, but the artifact
  was never committed — the forensic doc at
  `docs/audits/equities_v8_levers_forensic.md` had the numbers, the registry
  did not. Resolved by persisting a metadata-only stub (no model binary)
  and registering as `experimental`. Going forward: when a forensic doc says
  "register as experimental", actually run the registry write — `_auto_register_model`
  only fires inside the training CLI, so a manual run on gmk needs a follow-up
  `sibyl model scan` + status edit, or the validator will keep re-firing.

## Lessons learned

### IBKR Gateway on gmk (2026-05-09)

**One-line summary**: bare-metal IB Gateway 10.45 + IBC 3.23.0, headless via
Xvfb under a systemd user unit. NOT docker, NOT TWS, NOT Client Portal API.

**The four IBKR "gateways" — don't confuse them**:

| Product | Protocol | Port | Sibyl uses? |
|---|---|---|---|
| Client Portal Web API Gateway (`clientportal.gw.zip`) | HTTPS REST on localhost | 5000 | **No** — separate session, separate auth |
| IB Gateway desktop app | TWS API binary socket | 4001 live / 4002 paper | **Yes** — `ib_async` |
| TWS (Trader Workstation) desktop | TWS API binary socket | 7496 live / 7497 paper | Yes (alt) |
| FIX CTCI Gateway | FIX protocol | n/a | No (institutional only) |

**Auth gotchas**:

- Paper account has its own username (e.g. `shmfip143`, NOT `DUQ819212` which
  is the *account number*) AND its own password. Live password does not work.
- Paper-account password reset via the live portal hits error `PREC09` and
  requires customer service. The new password landed at:
  Account Management (paper view) → Settings → some buried path the user
  finally found by clicking around. Document the path next time.
- Live login from a new IP triggers a "trust this device" + 2FA dialog that
  **must be clicked through on the physical gmk monitor** the first time.
  Paper accounts skip 2FA entirely — restarts after that are silent.

**Run-script trap**: IBC ships **two** start scripts. Use `gatewaystart.sh`
for IB Gateway, **not** `twsstart.sh`. They look identical but `twsstart.sh`
sets `APP=TWS` which makes `ibcstart.sh` look for `tws.vmoptions` in the
wrong directory. The wrong script may *appear* to work on first run because
the wrong-path fallback hits — until the gateway populates the wrong dir
with `jars/` on first run, and subsequent runs fail with
"Neither tws.vmoptions nor ibgateway.vmoptions could be found".

**Systemd unit gotchas**:

- `twsstart.sh` / `gatewaystart.sh` default to spawning xterm in the
  *background* and exiting. Without `-inline`, systemd sees the immediate
  exit and marks the unit dead while Java keeps running detached. Always
  pass `-inline`.
- The bundled scripts hardcode `TWSUSERID=` and `TWSPASSWORD=` (empty),
  which **overrides** anything from `EnvironmentFile`. Patch them to
  `TWSUSERID="${TWSUSERID:-}"` so env passes through. Same for
  `TWS_MAJOR_VRSN`, `IBC_PATH`, `JAVA_PATH`.
- Even with the script fixed, if you depend on a graphical session
  (`WantedBy=graphical-session.target`), the unit only fires when someone
  is logged into Sway. After a reboot with no auto-login, gateway never
  starts. Two fixes: (a) GDM autologin, or (b) self-managed Xvfb in the
  unit + `WantedBy=default.target` + `Linger=yes`.

**Headless approach (chosen)**:

- `loginctl enable-linger sibyl` — user manager starts at boot.
- Unit's `ExecStart` wraps `/usr/bin/Xvfb :99 ... & sleep 2 && exec
  gatewaystart.sh -inline`. Xvfb dies with the cgroup on stop.
- `WantedBy=default.target` (no graphical session needed).
- `Restart=on-failure` + the `pkill IbcTws` test confirms self-healing.

**Layout** (gmk):
```
~/Jts/ibgateway/1045/        (IB Gateway 10.45 binaries; rename version-less
                              install dir to 1045/ so IBC finds it)
~/Jts/1045/                  (TWS settings, encrypted xml, user-name-encoded
                              subdirectory)
~/ibc/                       (IBC 3.23.0)
~/ibc/sibyl.env              (chmod 600; TWSUSERID + TWSPASSWORD)
~/ibc/config.ini             (TradingMode=paper, OverrideTwsApiPort=4002,
                              ReadOnlyApi=no, AcceptIncomingConnectionAction=accept)
~/.config/systemd/user/ibgateway.service
/etc/sudoers.d/claude-code   (NOPASSWD scoped to apt/dpkg/systemctl/ufw/loginctl)
```

**Sibyl side**:
- `scripts/test_ibkr_connection.py` — 5-stage smoke test, run after any
  gateway change or Sibyl `[ibkr]` extra reinstall.
- `IBKRClient` (`src/sibyl/exchanges/ibkr/`) uses `ib_async`, defaults
  match (`host=127.0.0.1`, `port=4002`, `paper=true`).
- TODO: tighten gateway's API listener to `127.0.0.1:4002` (currently
  `*:4002`). One checkbox in IB Gateway → Configure → Settings → API
  → "Allow connections from localhost only".

**Don't repeat**:
- Do not try the gnzsnz docker image. Port mismatch (jts.ini
  `LocalServerPort=4000` vs socat `4004→4002`), no way to dismiss
  post-login config dialog without VNC.
- Do not waste time hunting for an "API key" — there isn't one for
  TWS API or Client Portal. Auth is the running gateway session.
- Do not retry the paper login many times — IBKR locks the *live*
  parent account after ~5 paper-login failures.

### Ops dashboard authentication (2026-05-09)

**The dashboard runs two layers of auth** that you must satisfy *both* of
to reach a role-gated endpoint:

1. **Outer Bearer middleware** (`_BearerAuthMiddleware` in
   `src/sibyl/monitoring/ops_dashboard.py:1765`) checks
   ``Authorization: Bearer <token>`` against ``$SIBYL_DASHBOARD_TOKEN``
   on every non-static, non-WS path. Fails first with
   *"Missing or malformed Authorization header"* (no Bearer) or
   *"Invalid bearer token"* (wrong value).

2. **Per-route role check** (`require_role(...)` from
   `src/sibyl/monitoring/auth.py`) reads ``X-API-Key`` and resolves
   it against ``$SIBYL_DASHBOARD_{ADMIN,ANALYST,PUBLIC}_KEY``.
   Fails second with *"Invalid or missing API key"* /
   *"Insufficient permissions"*.

**Where the env vars live**: ``/etc/sibyl/env`` (root-owned, group
``sibyl``, mode 0640). Dashboard's systemd unit reads it via
``EnvironmentFile=/etc/sibyl/env``. ``~/sibyl/.env`` is *not* read by
the dashboard — putting dashboard keys there silently no-ops.

**Single-key shortcut**: setting ``SIBYL_DASHBOARD_TOKEN`` and
``SIBYL_DASHBOARD_ADMIN_KEY`` to the *same* value lets one credential
pass both layers. Acceptable for single-operator NucBox; split per
person if more than one human ever needs access.

**Dashboard restart caveat**: ``TimeoutStopSec=30`` on
``sibyl-dashboard.service`` means a SIGTERM grace period of up to 30s
during ``systemctl restart``. The portal returns 503 during that
window. Drop to 5s if faster cutover matters more than draining
in-flight requests.

**curl recipe for debugging**::

    curl -sS \
      -H 'Authorization: Bearer <SIBYL_DASHBOARD_TOKEN>' \
      -H 'X-API-Key: <SIBYL_DASHBOARD_ADMIN_KEY>' \
      http://gmk:8271/api/<endpoint>
