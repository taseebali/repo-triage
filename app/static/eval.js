const container = document.getElementById("eval-content");

function pct(x) {
  return `${Math.round(x * 100)}%`;
}

function barChart(cases) {
  const rowH = 22;
  const barMaxW = 260;
  const height = cases.length * rowH + 30;
  const width = 560;
  let bars = "";
  cases.forEach((c, i) => {
    const y = 20 + i * rowH;
    const fileW = c.status === "ok" && c.file_match ? barMaxW : barMaxW * 0.04;
    const causeW = c.status === "ok" && c.root_cause_match ? barMaxW : barMaxW * 0.04;
    bars += `
      <text x="0" y="${y + 7}" class="chart-label">${escapeHtml(c.id)}</text>
      <rect x="90" y="${y - 2}" width="${barMaxW}" height="7" class="chart-bar-bg" />
      <rect x="90" y="${y - 2}" width="${fileW}" height="7" fill="${c.status === "ok" && c.file_match ? "#22c55e" : "#ef4444"}" />
      <rect x="90" y="${y + 7}" width="${barMaxW}" height="7" class="chart-bar-bg" />
      <rect x="90" y="${y + 7}" width="${causeW}" height="7" fill="${c.status === "ok" && c.root_cause_match ? "#22c55e" : "#ef4444"}" />
    `;
  });
  return `
    <svg viewBox="0 0 ${width} ${height}" width="100%" style="max-width:${width}px">
      <text x="90" y="12" class="chart-label">■ file match (top)   ■ root cause (bottom)</text>
      ${bars}
    </svg>
  `;
}

async function load() {
  let data;
  try {
    const resp = await fetch("/api/eval/results");
    if (resp.status === 404) {
      container.innerHTML = `<div class="empty-state">No eval results yet. Run <code>python -m eval.run_eval</code> to generate <code>eval/results.json</code>.</div>`;
      return;
    }
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    data = await resp.json();
  } catch (err) {
    container.innerHTML = `<div class="error-box">Failed to load eval results: ${escapeHtml(String(err))}</div>`;
    return;
  }

  const calibrationRows = (data.confidence_calibration || [])
    .map(
      (c) => `<tr><td>${escapeHtml(c.confidence)}</td><td>${c.n}</td><td>${pct(c.file_match_rate)}</td><td>${pct(c.root_cause_match_rate)}</td></tr>`
    )
    .join("");

  const caseRows = (data.cases || [])
    .map((c) => {
      if (c.status !== "ok") {
        return `<tr><td>${escapeHtml(c.id)}</td><td colspan="6" style="color:var(--error)">error: ${escapeHtml(c.error || "")}</td></tr>`;
      }
      return `<tr>
        <td>${escapeHtml(c.id)}</td>
        <td>${c.file_match ? "✅" : "❌"}</td>
        <td>${c.root_cause_match ? "✅" : "❌"}</td>
        <td>${c.tool_calls}${c.budget_exhausted ? " ⚠️" : ""}</td>
        <td><span class="badge ${c.confidence}">${escapeHtml(c.confidence)}</span></td>
        <td>$${(c.est_cost_usd || 0).toFixed(4)}</td>
        <td>${c.seconds}s</td>
      </tr>`;
    })
    .join("");

  container.innerHTML = `
    <div class="card">
      <p style="margin-top:0"><b>Provider:</b> ${escapeHtml(data.provider || "—")} &nbsp; <b>Model:</b> ${escapeHtml(data.model)} &nbsp; <b>Cases:</b> ${data.cases_run} run${
        data.cases_skipped && data.cases_skipped.length ? `, ${data.cases_skipped.length} skipped` : ""
      }</p>
      <table class="data-table">
        <tr><th>File-match rate</th><td>${pct(data.file_match_rate)}</td></tr>
        <tr><th>Root-cause match rate</th><td>${pct(data.root_cause_match_rate)}</td></tr>
        <tr><th>Avg tool calls / case</th><td>${data.avg_tool_calls.toFixed(1)}</td></tr>
        <tr><th>Total tokens (in / out)</th><td>${data.total_input_tokens.toLocaleString()} / ${data.total_output_tokens.toLocaleString()}</td></tr>
        <tr><th>Est. total cost</th><td>$${data.total_est_cost_usd.toFixed(4)}</td></tr>
      </table>
    </div>

    <h2>Confidence calibration</h2>
    <div class="card">
      <table class="data-table">
        <thead><tr><th>Confidence</th><th>n</th><th>File-match rate</th><th>Root-cause match rate</th></tr></thead>
        <tbody>${calibrationRows || `<tr><td colspan="4">No completed cases.</td></tr>`}</tbody>
      </table>
    </div>

    <h2>Per-case results</h2>
    <div class="card">${barChart(data.cases || [])}</div>
    <div class="card" style="overflow-x:auto">
      <table class="data-table">
        <thead><tr><th>Case</th><th>File match</th><th>Root cause</th><th>Tool calls</th><th>Confidence</th><th>Cost</th><th>Time</th></tr></thead>
        <tbody>${caseRows}</tbody>
      </table>
    </div>
  `;
}

load();
