/**
 * Sibyl dead-man's-switch — external uptime probe on Cloudflare's edge.
 *
 * Closes the "watchdog-of-the-watchdogs" hole from the 2026-07 liveness
 * audit: every on-host pager (sweeper, watchdogs, cron digest) dies with the
 * host, the user manager, or the tunnel. This Worker runs OUTSIDE gmk's
 * failure domain: a cron trigger probes the dashboard /health through the
 * public tunnel hostname and posts to Slack when it goes dark.
 *
 * State machine (panel-reviewed 2026-07-16): timestamp-based, not a
 * counter — idempotent under KV eventual consistency and (unlikely)
 * overlapping crons. Alert when the last SUCCESSFUL probe is older than
 * DOWN_AFTER_MS (~2 missed 5-min probes), re-alert every REALERT_MS while
 * down, one best-effort recovery notice. `alertedAt` is cleared on
 * recovery UNCONDITIONALLY — losing a recovery notice is acceptable;
 * delaying the NEXT incident's page (which a sticky alertedAt would do)
 * is not.
 *
 * Secrets/bindings (see ../README.md): SLACK_WEBHOOK_URL (secret),
 * DEADMAN_KV (KV namespace), optional STATE_TOKEN (secret) to enable the
 * status endpoint. Config via vars: TARGET_URL.
 */

const DOWN_AFTER_MS = 10 * 60 * 1000; // ~2 missed 5-min probes
const REALERT_MS = 30 * 60 * 1000; // while down
const PROBE_TIMEOUT_MS = 10_000;
const SLACK_TIMEOUT_MS = 10_000;
const STATE_KEY = "deadman_state_v2";

async function fetchWithTimeout(url, opts, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...opts, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function probe(target, now) {
  // Cache-buster + explicit no-cache: the target sits behind the same
  // Cloudflare zone, and a stale cached 200 would make the probe lie
  // during exactly the outage it exists to catch. Redirects are refused —
  // a 3xx onto some generic 200 page is not health.
  const url = new URL(target);
  url.searchParams.set("dm", String(now));
  try {
    const res = await fetchWithTimeout(
      url,
      {
        headers: {
          "user-agent": "sibyl-deadman/1",
          "cache-control": "no-cache",
          pragma: "no-cache",
        },
        redirect: "manual",
        cf: { cacheTtl: 0 },
      },
      PROBE_TIMEOUT_MS,
    );
    return { ok: res.status === 200, detail: `HTTP ${res.status}` };
  } catch (err) {
    return { ok: false, detail: `${err.name}: ${err.message}`.slice(0, 200) };
  }
}

async function slack(env, text) {
  if (!env.SLACK_WEBHOOK_URL) return false;
  try {
    const res = await fetchWithTimeout(
      env.SLACK_WEBHOOK_URL,
      {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ text }),
      },
      SLACK_TIMEOUT_MS,
    );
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
  const result = await probe(target, now);
  const state = await loadState(env);

  // First-ever run: seed lastSuccessAt to now so a deploy during an
  // outage still pages after DOWN_AFTER_MS (not instantly on tick 1).
  let lastSuccessAt = state.lastSuccessAt ?? now;
  let alertedAt = state.alertedAt ?? 0;

  if (result.ok) {
    lastSuccessAt = now;
    if (alertedAt) {
      // Best-effort recovery notice; alertedAt clears REGARDLESS of
      // delivery so a fresh incident is never throttled by a stale stamp.
      await slack(env, `:white_check_mark: sibyl dead-man: ${target} reachable again.`);
      alertedAt = 0;
    }
  } else {
    const downForMs = now - lastSuccessAt;
    if (downForMs >= DOWN_AFTER_MS && now - alertedAt >= REALERT_MS) {
      const sent = await slack(
        env,
        `:rotating_light: *sibyl DEAD-MAN*: ${target} unreachable for ` +
          `${Math.round(downForMs / 60000)} min (latest: ${result.detail}). ` +
          `gmk, the tunnel, or the dashboard is down — every on-host pager ` +
          `may be dark with it.`,
      );
      if (sent) alertedAt = now;
      // Failed send leaves alertedAt untouched → retried next 5-min tick.
    }
  }

  const newState = {
    lastSuccessAt,
    alertedAt,
    lastProbeAt: now,
    lastDetail: result.detail,
    ok: result.ok,
  };
  try {
    await env.DEADMAN_KV.put(STATE_KEY, JSON.stringify(newState));
  } catch {
    // KV write failure degrades toward re-paging (never toward silence) —
    // the right failure direction for a dead-man's switch.
  }
  return newState;
}

export default {
  async scheduled(event, env, _ctx) {
    // Awaited (not waitUntil) so script errors surface in cron metrics.
    await runCheck(env, event.scheduledTime || Date.now());
  },
  // Status endpoint — availability intel for a trading host, so it is
  // DISABLED unless the operator sets a STATE_TOKEN secret and passes it:
  //   curl "https://<worker>.workers.dev/?token=<STATE_TOKEN>"
  async fetch(request, env) {
    if (!env.STATE_TOKEN) return new Response("not found", { status: 404 });
    const token = new URL(request.url).searchParams.get("token");
    if (token !== env.STATE_TOKEN) return new Response("unauthorized", { status: 401 });
    const state = await loadState(env);
    return new Response(JSON.stringify(state, null, 1), {
      headers: { "content-type": "application/json" },
    });
  },
};
