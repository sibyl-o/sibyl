/* ActionPanel — confirm-then-fire buttons for ADMIN ops.
 *
 * Usage: SibylWidgets.ActionPanel.callApi('/api/portal/halt-strategy', body, btnEl)
 *   - shows confirm; on confirm fires POST; flashes button green/red.
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

  async function callApi(url, body, btnEl) {
    if (btnEl && btnEl.dataset && btnEl.dataset.busy === "1") return;
    if (btnEl) {
      btnEl.dataset.busy = "1";
      btnEl.disabled = true;
    }
    let result;
    try {
      const App = window.SibylPortal;
      result = await App.fetchJSON(url, {
        method: "POST",
        body: JSON.stringify(body || {}),
      });
      if (btnEl) {
        btnEl.classList.add("success");
        setTimeout(() => btnEl.classList.remove("success"), 800);
      }
    } catch (err) {
      result = { ok: false, error: err.message || String(err) };
      if (btnEl) {
        btnEl.classList.add("danger");
        setTimeout(() => btnEl.classList.remove("danger"), 1200);
      }
      console.warn("ActionPanel error:", err);
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.dataset.busy = "0";
      }
    }
    return result;
  }

  function confirm(msg) {
    return window.confirm(msg);
  }

  window.SibylWidgets.ActionPanel = { callApi, confirm };
})();
