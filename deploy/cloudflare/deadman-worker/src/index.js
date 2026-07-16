/**
 * Sibyl dead-man's-switch — external uptime probe on Cloudflare's edge.
 *
 * Closes the "watchdog-of-the-watchdogs" hole from the 2026-07 liveness
 * audit: every on-host pager (sweeper, watchdogs, cron digest) dies with the
 * host, the user manager, or the tunnel. This Worker runs OUTSIDE gmk's
 * failure domain: a cron trigger probes the dashboard /health through the
 * public tunnel hostname and posts to Slack when it goes dark.
 *
 * State (consecutive failures, last alert time) lives in a KV namespace so
 * a single flaky probe doesn't page — alert on the 2nd consecutive failure
 * (cron every 5 min → pages within ~10 min of an outage), re-alert every
 * REALERT_MS while down, one recovery notice when the probe comes back.
 *
 * Secrets/bindings (see ../README.md): SLACK_WEBHOOK_URL (secret),
 * DEADMAN_KV (KV namespace). Config via vars: TARGET_URL.
 */

const FAILURES_BEFORE_ALERT = 2;
const REALERT_MS = 30 * 60 * 1000; // 30 min while down
const PROBE_TIMEOUT_MS = 10_000;
const STATE_KEY = "deadman_state_v1";

async function probe(url) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS);
  try {
    const res = await fetch(url, {
      signal: controller.signal,
      headers: { "user-agent": "sibyl-deadman/1" },
      cf: { cacheTtl: 0 },
    });
    return { ok: res.status === 200, detail: `HTTP ${res.status}` };
  } catch (err) {
    return { ok: false, detail: `${err.name}: ${err.message}`.slice(0, 200) };
  } finally {
    clearTimeout(timer);
  }
}

async function slack(env, text) {
  if (!env.SLACK_WEBHOOK_URL) return false;
  try {
    const res = await fetch(env.SLACK_WEBHOOK_URL, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ text }),
    });
    return res.ok;
  } catch {
    return false;
  }
}

async function loadState(env) {
  try {
    const raw = await env.DEADMAN_KV.get(STATE_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

async function runCheck(env, now) {
  const target = env.TARGET_URL || "https://sibyl.oldham.io/health";
  const result = await probe(target);
  const state = await loadState(env);
  const failures = result.ok ? 0 : (state.failures || 0) + 1;
  let alertedAt = state.alertedAt || 0;

  if (!result.ok && failures >= FAILURES_BEFORE_ALERT) {
    if (now - alertedAt >= REALERT_MS) {
      const sent = await slack(
        env,
        `:rotating_light: *sibyl DEAD-MAN*: ${target} unreachable ` +
          `(${failures} consecutive probes, latest: ${result.detail}). ` +
          `gmk, the tunnel, or the dashboard is down — every on-host pager ` +
          `may be dark with it.`,
      );
      if (sent) alertedAt = now;
    }
  } else if (result.ok && alertedAt) {
    const sent = await slack(
      env,
      `:white_check_mark: sibyl dead-man: ${target} reachable again.`,
    );
    if (sent) alertedAt = 0;
  }

  const newState = {
    failures,
    alertedAt,
    lastProbeAt: now,
    lastDetail: result.detail,
    ok: result.ok,
  };
  try {
    await env.DEADMAN_KV.put(STATE_KEY, JSON.stringify(newState));
  } catch {
    // KV write failure degrades to stateless (may re-page) — acceptable.
  }
  return newState;
}

export default {
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(runCheck(env, Date.now()));
  },
  // Manual check / status page: `curl https://<worker>.workers.dev/`
  async fetch(_request, env) {
    const state = await loadState(env);
    return new Response(JSON.stringify(state, null, 1), {
      headers: { "content-type": "application/json" },
    });
  },
};
