/* LLMChat — UI for /api/llm/ask. Renders user/assistant turns
 * with citations + Grafana deep-link.
 *
 * Usage: SibylWidgets.LLMChat.mount(rootEl);
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};
  const App = window.SibylPortal;

  function mount(root) {
    if (!root) return null;
    root.innerHTML = `
      <div class="chat-thread"></div>
      <div class="chat-input">
        <input type="text" placeholder="Ask Sibyl about live state, e.g. 'why is crypto PnL down today?'" />
        <button class="primary">Ask</button>
      </div>
    `;
    const thread = root.querySelector(".chat-thread");
    const input = root.querySelector("input");
    const btn = root.querySelector("button");

    async function ask() {
      const q = input.value.trim();
      if (!q) return;
      input.value = "";
      const userTurn = renderTurn("user", q);
      thread.appendChild(userTurn);
      const placeholder = renderTurn("assistant", "thinking…");
      thread.appendChild(placeholder);
      btn.disabled = true;
      try {
        const ans = await App.fetchJSON("/api/llm/ask", {
          method: "POST",
          body: JSON.stringify({ question: q }),
        });
        thread.removeChild(placeholder);
        thread.appendChild(renderAnswer(ans));
      } catch (err) {
        thread.removeChild(placeholder);
        thread.appendChild(renderTurn("assistant", `error: ${err.message || err}`));
      } finally {
        btn.disabled = false;
      }
    }

    btn.addEventListener("click", ask);
    input.addEventListener("keydown", e => { if (e.key === "Enter") ask(); });

    return { ask };
  }

  function renderTurn(role, text) {
    const div = document.createElement("div");
    div.className = `chat-msg ${role}`;
    div.innerHTML = `
      <div class="hdr">${role}</div>
      <div class="body">${App.escapeHtml(text)}</div>
    `;
    return div;
  }

  function renderAnswer(ans) {
    const div = document.createElement("div");
    div.className = "chat-msg assistant";
    let citations = "";
    if (ans.citations && ans.citations.length) {
      citations = `<div class="citations">${ans.citations.length} tool call${ans.citations.length === 1 ? "" : "s"}: `
        + ans.citations.map(c => `${App.escapeHtml(c.tool)}<span class="muted">(${App.escapeHtml(c.result_summary || "")})</span>`).join(" · ")
        + `</div>`;
    }
    let link = "";
    if (ans.grafana_link) {
      link = `<div class="citations"><a href="${ans.grafana_link}" target="_blank" rel="noopener">↗ open in Grafana</a></div>`;
    }
    div.innerHTML = `
      <div class="hdr">assistant <span class="muted">· ${ans.elapsed_ms || 0}ms</span></div>
      <div class="body">${App.escapeHtml(ans.text || "")}</div>
      ${citations}${link}
    `;
    return div;
  }

  window.SibylWidgets.LLMChat = { mount };
})();
