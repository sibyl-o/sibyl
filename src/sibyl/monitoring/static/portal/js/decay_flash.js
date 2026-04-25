/* Sibyl Ops Portal — decay-flash helpers.
 *
 * Registers `flash(el, direction)` and `flashIfChanged(el, newValue, opts?)`
 * onto window.SibylPortal so per-page initializers can wire tick highlights
 * into their refresh loops.
 *
 * Usage:
 *   const el = document.getElementById("nav");
 *   App.flashIfChanged(el, navCents);     // diffs against data-prev-value
 *   el.textContent = fmtUSD(navCents);    // then update the visible text
 *
 *   // Or imperatively:
 *   App.flash(el, "up" | "down" | "neutral");
 */
(function () {
  "use strict";

  const App = window.SibylPortal = window.SibylPortal || {};

  const FLASH_CLASSES = ["flash-up", "flash-down", "flash-neutral"];
  const FLASH_DURATION_MS = 1500;

  /**
   * Apply a one-shot flash class to an element.
   *
   * Removes any existing flash class first to ensure consecutive flashes
   * actually re-trigger the animation (CSS animations don't restart if the
   * class is already present — we strip + reflow + add).
   */
  function flash(element, direction) {
    if (!element || !element.classList) return;
    let cls;
    if (direction === "up" || direction === "+" || direction === 1) {
      cls = "flash-up";
    } else if (direction === "down" || direction === "-" || direction === -1) {
      cls = "flash-down";
    } else {
      cls = "flash-neutral";
    }
    // Remove any active flash class so the animation restarts.
    FLASH_CLASSES.forEach(c => element.classList.remove(c));
    // Force a reflow so the next class addition re-triggers the animation.
    // Reading offsetWidth is the canonical reflow trick.
    void element.offsetWidth; // eslint-disable-line no-unused-expressions
    element.classList.add(cls);
    // Auto-strip after animation finishes so the element is "clean" for
    // the next change cycle.
    setTimeout(() => {
      try { element.classList.remove(cls); } catch (_) {}
    }, FLASH_DURATION_MS + 50);
  }

  /**
   * Compare a numeric value against the element's data-prev-value attribute,
   * flash up/down based on the diff, then store the new value.
   *
   * options:
   *   epsilon    — minimum absolute diff to consider a change (default 1e-9)
   *   direction  — force "up"/"down"/"neutral" (skip diff)
   *   firstSeen  — "neutral" | "skip" — what to do on first call (default skip)
   */
  function flashIfChanged(element, newValue, options) {
    if (!element) return;
    options = options || {};

    if (options.direction) {
      flash(element, options.direction);
      element.dataset.prevValue = String(newValue);
      return;
    }

    const epsilon = options.epsilon == null ? 1e-9 : options.epsilon;
    const prev = element.dataset.prevValue;
    const num = Number(newValue);

    if (prev === undefined || prev === null || prev === "") {
      // First observation — by default we don't flash so the page-load
      // doesn't strobe the entire UI.
      if (options.firstSeen === "neutral") {
        flash(element, "neutral");
      }
      element.dataset.prevValue = String(newValue);
      return;
    }

    const prevNum = Number(prev);
    if (Number.isFinite(num) && Number.isFinite(prevNum)) {
      const diff = num - prevNum;
      if (Math.abs(diff) > epsilon) {
        flash(element, diff > 0 ? "up" : "down");
      }
    } else if (String(prev) !== String(newValue)) {
      // Non-numeric change → neutral flash.
      flash(element, "neutral");
    }
    element.dataset.prevValue = String(newValue);
  }

  /**
   * Convenience: set element.textContent + flash if the parsed numeric value
   * changed. Returns true if a flash was triggered.
   */
  function setAndFlash(element, newValue, formattedText, options) {
    if (!element) return false;
    const had = element.dataset.prevValue;
    flashIfChanged(element, newValue, options);
    element.textContent = formattedText == null ? String(newValue) : formattedText;
    return had !== undefined && had !== "" && had !== String(newValue);
  }

  // Expose on the App singleton so per-page code can call these.
  App.flash = flash;
  App.flashIfChanged = flashIfChanged;
  App.setAndFlash = setAndFlash;
  App.DecayFlash = { flash, flashIfChanged, setAndFlash };
})();
