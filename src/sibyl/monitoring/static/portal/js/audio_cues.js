/* Sibyl Ops Portal — Audio cues.
 *
 * Three severity tiers, all synthesised on the fly via WebAudio so the
 * portal ships with no .ogg assets:
 *
 *   info     — 440 Hz sine, 100 ms, low volume
 *   warning  — 880 Hz → 440 Hz glide, 200 ms, mid volume
 *   critical — 1200 Hz square wave, 300 ms, full volume
 *
 * WS event mapping:
 *   recommendation_pending         → info
 *   kill_switch_change (halted)    → warning
 *   audit event w/ severity=critical → critical
 *
 * Mute state lives in localStorage under "sibyl-audio-muted". The mute
 * toggle is appended to the topbar next to the operator avatar / Cmd-K
 * trigger so the operator can silence cues at any time.
 *
 * Browser autoplay policies require a user gesture before audio plays
 * — we resume the AudioContext on the first click anywhere.
 */
(function () {
  "use strict";

  if (!window.SibylPortal) return;
  const App = window.SibylPortal;

  const LS_MUTE = "sibyl-audio-muted";

  let ctx = null;
  let resumed = false;

  function getCtx() {
    if (ctx) return ctx;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    try { ctx = new AC(); } catch (_) { return null; }
    return ctx;
  }

  function resumeOnGesture() {
    if (resumed) return;
    const c = getCtx();
    if (c && c.state === "suspended") {
      c.resume().catch(() => {});
    }
    resumed = true;
  }
  document.addEventListener("click", resumeOnGesture, { once: true, capture: true });
  document.addEventListener("keydown", resumeOnGesture, { once: true, capture: true });

  function isMuted() {
    return localStorage.getItem(LS_MUTE) === "1";
  }
  function setMuted(v) {
    if (v) localStorage.setItem(LS_MUTE, "1");
    else localStorage.removeItem(LS_MUTE);
    updateToggle();
  }

  /* ─────── Tone synth ─────── */

  function tone({ freq, type = "sine", durMs, volume = 0.2, glideTo = null }) {
    if (isMuted()) return;
    const c = getCtx();
    if (!c) return;
    const t0 = c.currentTime;
    const t1 = t0 + durMs / 1000;

    const osc = c.createOscillator();
    osc.type = type;
    osc.frequency.setValueAtTime(freq, t0);
    if (glideTo != null) {
      osc.frequency.exponentialRampToValueAtTime(Math.max(1, glideTo), t1);
    }
    const gain = c.createGain();
    // Quick linear attack + exponential decay for a non-clicky envelope.
    gain.gain.setValueAtTime(0, t0);
    gain.gain.linearRampToValueAtTime(volume, t0 + 0.01);
    gain.gain.exponentialRampToValueAtTime(0.0001, t1);

    osc.connect(gain).connect(c.destination);
    osc.start(t0);
    osc.stop(t1 + 0.02);
  }

  function play(severity) {
    if (severity === "info") {
      tone({ freq: 440, type: "sine", durMs: 100, volume: 0.10 });
    } else if (severity === "warning") {
      tone({ freq: 880, type: "sine", durMs: 200, volume: 0.20, glideTo: 440 });
    } else if (severity === "critical") {
      tone({ freq: 1200, type: "square", durMs: 300, volume: 0.30 });
    }
  }

  /* ─────── Topbar mute toggle ─────── */

  let toggleBtn = null;

  function updateToggle() {
    if (!toggleBtn) return;
    const muted = isMuted();
    toggleBtn.textContent = muted ? "🔇" : "🔊";
    toggleBtn.setAttribute("aria-pressed", muted ? "true" : "false");
    toggleBtn.title = muted ? "Audio muted (click to unmute)" : "Audio on (click to mute)";
    toggleBtn.classList.toggle("muted", muted);
  }

  function injectToggle() {
    const topbar = document.querySelector(".topbar");
    if (!topbar) return;
    if (document.getElementById("sibyl-audio-toggle")) return;
    const btn = document.createElement("button");
    btn.id = "sibyl-audio-toggle";
    btn.className = "audio-toggle";
    btn.type = "button";
    // Insert just before the cmdk trigger so it appears next to the
    // operator avatar / Cmd-K control as the spec requires.
    const trigger = document.getElementById("cmdk-trigger");
    if (trigger && trigger.parentNode) {
      trigger.parentNode.insertBefore(btn, trigger);
    } else {
      topbar.appendChild(btn);
    }
    btn.addEventListener("click", () => {
      setMuted(!isMuted());
      // Audible confirmation when unmuting.
      if (!isMuted()) {
        // Force-resume context first; play() returns silently if still suspended.
        resumeOnGesture();
        play("info");
      }
    });
    toggleBtn = btn;
    updateToggle();
  }

  /* ─────── WS event mapping ─────── */

  function onWsEvent(evt) {
    if (!evt || !evt.event) return;
    if (evt.event === "recommendation_pending") {
      play("info");
    } else if (evt.event === "kill_switch_change" && evt.halted) {
      play("warning");
    } else if (
      evt.event === "audit_event" ||
      evt.event === "operator_override" ||
      evt.event === "alert"
    ) {
      if ((evt.severity || "").toLowerCase() === "critical") play("critical");
    } else if ((evt.severity || "").toLowerCase() === "critical") {
      // Generic catch-all for any future critical event.
      play("critical");
    }
  }

  /* ─────── Boot ─────── */

  function boot() {
    injectToggle();
    if (typeof App.on === "function") {
      App.on("recommendation_pending", onWsEvent);
      App.on("kill_switch_change", onWsEvent);
      App.on("audit_event", onWsEvent);
      App.on("operator_override", onWsEvent);
      App.on("alert", onWsEvent);
      App.on("*", onWsEvent);
    }
    App.audio = {
      play,
      isMuted,
      setMuted,
    };
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
