/* Sibyl Ops Portal — conditional formatting helpers.
 *
 * Registers helpers that pick the right CSS class based on the cell's
 * semantic value (PnL sign+magnitude, risk vs limit, freshness age,
 * heartbeat health). Wires into per-page render functions.
 *
 * Usage:
 *   App.applyPnLClass(el, pnlDollars);
 *   App.applyRiskClass(el, value, limit);
 *   App.applyStaleClass(el, lastUpdateTsSeconds);
 *   App.applyHeartbeatClass(el, ageSeconds);
 *   App.applyConfidenceClass(el, prob01);
 */
(function () {
  "use strict";

  const App = window.SibylPortal = window.SibylPortal || {};

  // All possible classes managed by these helpers — used to clear before re-applying.
  const PNL_CLASSES = [
    "pnl-strong-positive",
    "pnl-positive",
    "pnl-flat",
    "pnl-negative",
    "pnl-strong-negative",
  ];
  const RISK_CLASSES = [
    "risk-cell--ok",
    "risk-cell--warning",
    "risk-cell--critical",
    "risk-cell--breached",
  ];
  const STALE_CLASSES = ["stale", "stale-30s", "stale-1h", "stale-1d"];
  const HEARTBEAT_CLASSES = ["heartbeat--fresh", "heartbeat--warm", "heartbeat--stale"];
  const CONFIDENCE_CLASSES = ["confidence--high", "confidence--medium", "confidence--low"];

  function _strip(el, classes) {
    if (!el || !el.classList) return;
    classes.forEach(c => el.classList.remove(c));
  }

  /**
   * Pick a PnL tier class based on the value (assumed dollars unless `bps`
   * option is set). Tiers (defaults):
   *
   *   strong-positive : >  $1,000
   *   positive        : >  $100
   *   flat            : |v| <= $100
   *   negative        : < -$100
   *   strong-negative : < -$1,000
   *
   * options:
   *   strongThreshold (default 1000)
   *   normalThreshold (default 100)
   *   bps             — if true, treat value as basis points (1 bp = 0.0001)
   *                     and apply scaled thresholds (default 200/20 bps).
   */
  function applyPnLClass(element, value, options) {
    if (!element) return;
    options = options || {};
    _strip(element, PNL_CLASSES);

    const num = Number(value);
    if (!Number.isFinite(num)) {
      element.classList.add("pnl-flat");
      return "pnl-flat";
    }

    let strong = options.strongThreshold;
    let normal = options.normalThreshold;
    if (options.bps) {
      if (strong == null) strong = 200;
      if (normal == null) normal = 20;
    } else {
      if (strong == null) strong = 1000;
      if (normal == null) normal = 100;
    }

    let cls;
    if (num >= strong) cls = "pnl-strong-positive";
    else if (num >= normal) cls = "pnl-positive";
    else if (num <= -strong) cls = "pnl-strong-negative";
    else if (num <= -normal) cls = "pnl-negative";
    else cls = "pnl-flat";

    element.classList.add(cls);
    return cls;
  }

  /**
   * Pick a risk tier based on value/limit ratio:
   *   0–50%   : ok
   *   50–80%  : warning
   *   80–95%  : critical
   *   >95%    : breached
   *
   * Negative limits are coerced to absolute. NaN limit → ok.
   */
  function applyRiskClass(element, value, limit, options) {
    if (!element) return;
    options = options || {};
    _strip(element, RISK_CLASSES);

    const v = Number(value);
    const l = Math.abs(Number(limit));
    if (!Number.isFinite(v) || !Number.isFinite(l) || l === 0) {
      element.classList.add("risk-cell--ok");
      return "risk-cell--ok";
    }

    const ratio = Math.abs(v) / l;
    const okT = options.okRatio == null ? 0.5 : options.okRatio;
    const warnT = options.warnRatio == null ? 0.8 : options.warnRatio;
    const critT = options.critRatio == null ? 0.95 : options.critRatio;

    let cls;
    if (ratio < okT) cls = "risk-cell--ok";
    else if (ratio < warnT) cls = "risk-cell--warning";
    else if (ratio < critT) cls = "risk-cell--critical";
    else cls = "risk-cell--breached";

    element.classList.add(cls);
    return cls;
  }

  /**
   * Apply a stale-data dimming class based on age (seconds) since last
   * update. Either pass a timestamp (epoch seconds) as `lastUpdateTs` or
   * a precomputed age via { ageSeconds }.
   *
   * Thresholds (defaults, all in seconds):
   *   <30      : (no class)
   *   30–3600  : .stale-30s   (slight dim)
   *   3600–86400 : .stale-1h  (more dim)
   *   >86400   : .stale-1d    (heavy dim + strikethrough)
   */
  function applyStaleClass(element, lastUpdateTs, options) {
    if (!element) return;
    options = options || {};
    _strip(element, STALE_CLASSES);

    let age;
    if (typeof lastUpdateTs === "number" && Number.isFinite(lastUpdateTs)) {
      // Heuristic: if value is < 1e10 it's seconds, else milliseconds.
      const now = Date.now() / 1000;
      const ts = lastUpdateTs < 1e10 ? lastUpdateTs : lastUpdateTs / 1000;
      age = now - ts;
    } else if (options && typeof options.ageSeconds === "number") {
      age = options.ageSeconds;
    } else {
      return;  // unknown → no class
    }

    if (!Number.isFinite(age) || age < 0) return;

    const t30s = options.t30s == null ? 30 : options.t30s;
    const t1h = options.t1h == null ? 3600 : options.t1h;
    const t1d = options.t1d == null ? 86400 : options.t1d;

    let cls = null;
    if (age >= t1d) cls = "stale-1d";
    else if (age >= t1h) cls = "stale-1h";
    else if (age >= t30s) cls = "stale-30s";

    if (cls) element.classList.add(cls);
    return cls;
  }

  /**
   * Heartbeat health class — fresh / warm / stale based on age.
   *   <60s    : fresh
   *   60–1800s: warm
   *   >1800s  : stale
   */
  function applyHeartbeatClass(element, ageSeconds, options) {
    if (!element) return;
    options = options || {};
    _strip(element, HEARTBEAT_CLASSES);

    const a = Number(ageSeconds);
    if (!Number.isFinite(a) || a < 0) {
      element.classList.add("heartbeat--stale");
      return "heartbeat--stale";
    }
    const warmT = options.warmThreshold == null ? 60 : options.warmThreshold;
    const staleT = options.staleThreshold == null ? 1800 : options.staleThreshold;

    let cls;
    if (a < warmT) cls = "heartbeat--fresh";
    else if (a < staleT) cls = "heartbeat--warm";
    else cls = "heartbeat--stale";

    element.classList.add(cls);
    return cls;
  }

  /**
   * Apply confidence tier (prob in [0,1]).
   *   >=0.7 : high
   *   >=0.4 : medium
   *   <0.4  : low
   */
  function applyConfidenceClass(element, prob, options) {
    if (!element) return;
    options = options || {};
    _strip(element, CONFIDENCE_CLASSES);

    const p = Number(prob);
    if (!Number.isFinite(p)) return;
    const high = options.highThreshold == null ? 0.7 : options.highThreshold;
    const med = options.mediumThreshold == null ? 0.4 : options.mediumThreshold;

    let cls;
    if (p >= high) cls = "confidence--high";
    else if (p >= med) cls = "confidence--medium";
    else cls = "confidence--low";
    element.classList.add(cls);
    return cls;
  }

  // Expose on the App singleton.
  App.applyPnLClass = applyPnLClass;
  App.applyRiskClass = applyRiskClass;
  App.applyStaleClass = applyStaleClass;
  App.applyHeartbeatClass = applyHeartbeatClass;
  App.applyConfidenceClass = applyConfidenceClass;
  App.ConditionalFormatting = {
    applyPnLClass,
    applyRiskClass,
    applyStaleClass,
    applyHeartbeatClass,
    applyConfidenceClass,
  };
})();
