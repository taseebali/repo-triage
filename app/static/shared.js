// Shared across all pages: theme toggle, nav active-state, report-card renderer.

function initTheme() {
  const stored = localStorage.getItem("triage-theme");
  if (stored) document.documentElement.setAttribute("data-theme", stored);
  const btn = document.getElementById("theme-toggle");
  if (!btn) return;
  const sync = () => {
    const current = document.documentElement.getAttribute("data-theme") ||
      (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    btn.textContent = current === "dark" ? "☀️" : "🌙";
  };
  sync();
  btn.addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme") ||
      (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("triage-theme", next);
    sync();
  });
}

function initNav() {
  const path = window.location.pathname;
  document.querySelectorAll("nav.topnav a[data-path]").forEach((a) => {
    if (a.getAttribute("data-path") === path) a.classList.add("active");
  });
}

function escapeHtml(s) {
  const div = document.createElement("div");
  div.textContent = s == null ? "" : String(s);
  return div.innerHTML;
}

// Renders a full report (schema: TriageReport + tool_calls_used/budget_exhausted/
// input_tokens/output_tokens) as the shared report-card HTML.
function renderReportCard(report) {
  const confidence = report.confidence || "low";
  const files = (report.affected_files || []).length
    ? `<ul class="files">${report.affected_files.map((f) => `<li><code>${escapeHtml(f)}</code></li>`).join("")}</ul>`
    : `<p style="color:var(--text-dim)">(none named)</p>`;
  const trace = (report.reasoning_trace || []).length
    ? `<ol class="trace">${report.reasoning_trace.map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ol>`
    : `<p style="color:var(--text-dim)">(no trace)</p>`;

  const metaParts = [];
  if (typeof report.tool_calls_used === "number") {
    metaParts.push(`<span><b>${report.tool_calls_used}</b> tool calls${report.budget_exhausted ? " (budget hit ⚠️)" : ""}</span>`);
  }
  if (typeof report.input_tokens === "number") {
    metaParts.push(`<span><b>${report.input_tokens.toLocaleString()}</b> in / <b>${report.output_tokens.toLocaleString()}</b> out tokens</span>`);
  }
  const meta = metaParts.length ? `<div class="meta-row">${metaParts.join("")}</div>` : "";

  return `
    <div class="report-card">
      <div class="headline">
        <span class="badge ${confidence}">${escapeHtml(confidence)} confidence</span>
      </div>
      <div class="field-label">Likely root cause</div>
      <p>${escapeHtml(report.likely_root_cause)}</p>
      <div class="field-label">Affected files</div>
      ${files}
      <div class="field-label">Suggested fix approach</div>
      <p>${escapeHtml(report.suggested_fix_approach)}</p>
      <div class="field-label">Reasoning trace</div>
      ${trace}
      ${meta}
    </div>
  `;
}

document.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initNav();
});
