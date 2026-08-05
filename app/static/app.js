const form = document.getElementById("triage-form");
const submitBtn = document.getElementById("submit-btn");
const statusLine = document.getElementById("status-line");
const statusText = document.getElementById("status-text");
const traceSection = document.getElementById("trace-section");
const tracePanel = document.getElementById("trace-panel");
const resultSection = document.getElementById("result-section");
const resultContainer = document.getElementById("result-container");
const errorSection = document.getElementById("error-section");
const errorBox = document.getElementById("error-box");

function appendTrace(html) {
  const atBottom = tracePanel.scrollHeight - tracePanel.scrollTop <= tracePanel.clientHeight + 20;
  tracePanel.insertAdjacentHTML("beforeend", html + "\n");
  if (atBottom) tracePanel.scrollTop = tracePanel.scrollHeight;
}

function handleEvent(event) {
  switch (event.type) {
    case "status":
      statusText.textContent = event.message;
      break;
    case "tool_call":
      statusText.textContent = `Calling ${event.tool}…`;
      appendTrace(`<span class="ev-tool">→ ${escapeHtml(event.tool)}</span>(${escapeHtml(JSON.stringify(event.input))})`);
      break;
    case "tool_result": {
      const tag = event.is_error ? "ev-error" : event.cached ? "ev-cached" : "";
      const note = event.is_error ? " [error]" : event.cached ? " [cached]" : "";
      appendTrace(`  <span class="${tag}">← ${escapeHtml((event.preview || "").slice(0, 200))}${note}</span>`);
      break;
    }
    case "final":
      statusText.textContent = "Finalizing report…";
      break;
    case "complete":
      finish(event.response);
      break;
    case "error":
      fail(event.message);
      break;
  }
}

function finish(response) {
  statusLine.style.display = "none";
  resultSection.style.display = "";
  resultContainer.innerHTML = renderReportCard(response);
  submitBtn.disabled = false;
}

function fail(message) {
  statusLine.style.display = "none";
  errorSection.style.display = "";
  errorBox.textContent = message;
  submitBtn.disabled = false;
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const issueUrl = document.getElementById("issue_url").value.trim();
  const repoUrl = document.getElementById("repo_url").value.trim();

  submitBtn.disabled = true;
  statusLine.style.display = "";
  statusText.textContent = "Starting…";
  traceSection.style.display = "";
  tracePanel.innerHTML = "";
  resultSection.style.display = "none";
  errorSection.style.display = "none";

  try {
    const resp = await fetch("/triage/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ issue_url: issueUrl, repo_url: repoUrl || null }),
    });
    if (!resp.ok || !resp.body) {
      const detail = await resp.text().catch(() => resp.statusText);
      fail(`Request failed (${resp.status}): ${detail}`);
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop();
      for (const part of parts) {
        const line = part.split("\n").find((l) => l.startsWith("data: "));
        if (!line) continue;
        try {
          handleEvent(JSON.parse(line.slice(6)));
        } catch (_) {
          // ignore malformed SSE chunk
        }
      }
    }
  } catch (err) {
    fail(String(err));
  }
});
