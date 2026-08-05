const container = document.getElementById("history-content");
const detailCache = {};

async function loadList() {
  let reports;
  try {
    const resp = await fetch("/api/reports");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    reports = await resp.json();
  } catch (err) {
    container.innerHTML = `<div class="error-box">Failed to load history: ${escapeHtml(String(err))}</div>`;
    return;
  }

  if (!reports.length) {
    container.innerHTML = `<div class="empty-state">No reports yet — run a triage from the <a href="/">Triage</a> page first.</div>`;
    return;
  }

  const rows = reports
    .map(
      (r) => `
      <tr class="history-item" data-filename="${escapeHtml(r.filename)}">
        <td>${escapeHtml(r.timestamp)}</td>
        <td>${escapeHtml(r.issue_url)}</td>
        <td><span class="badge ${r.confidence}">${escapeHtml(r.confidence)}</span></td>
      </tr>
      <tr class="history-detail-row" data-for="${escapeHtml(r.filename)}" style="display:none">
        <td colspan="3"><div class="history-detail" id="detail-${escapeHtml(r.filename)}"></div></td>
      </tr>
    `
    )
    .join("");

  container.innerHTML = `
    <div class="card" style="overflow-x:auto">
      <table class="data-table">
        <thead><tr><th>When</th><th>Issue</th><th>Confidence</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
  `;

  container.querySelectorAll(".history-item").forEach((row) => {
    row.addEventListener("click", () => toggleDetail(row.dataset.filename));
  });
}

async function toggleDetail(filename) {
  const detailRow = container.querySelector(`.history-detail-row[data-for="${cssEscape(filename)}"]`);
  const detailDiv = document.getElementById(`detail-${filename}`);
  const isOpen = detailRow.style.display !== "none";
  if (isOpen) {
    detailRow.style.display = "none";
    return;
  }
  detailRow.style.display = "";
  if (!detailCache[filename]) {
    detailDiv.innerHTML = "Loading…";
    try {
      const resp = await fetch(`/api/reports/${encodeURIComponent(filename)}`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      detailCache[filename] = await resp.json();
    } catch (err) {
      detailDiv.innerHTML = `<div class="error-box">Failed to load: ${escapeHtml(String(err))}</div>`;
      return;
    }
  }
  const data = detailCache[filename];
  detailDiv.innerHTML = `<p><a href="${escapeHtml(data.issue_url)}" target="_blank" rel="noopener">${escapeHtml(data.issue_url)}</a></p>${renderReportCard(data.report)}`;
}

function cssEscape(s) {
  return s.replace(/[^a-zA-Z0-9_-]/g, (c) => `\\${c}`);
}

loadList();
