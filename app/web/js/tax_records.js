/* ============================================================
   tax_records.js — Tax Records screen logic
   Matches Figma prototype controls, pills, and dynamic calculations
   ============================================================ */

let activeCycle = null;
let currentFilterStatus = "all";
let allCyclesList = [];
let selectedYearCycleId = null; // null = current active cycle view

document.addEventListener("DOMContentLoaded", () => {
  renderSidebar("tax_records");
  loadCycle();
  loadCyclesDropdown();

  const searchInput = document.getElementById("search-input");
  if (searchInput) {
    searchInput.addEventListener("input", debounce(loadRecords, 250));
  }

  // Pill click handlers
  const pillBtns = document.querySelectorAll("#status-pill-group .tab-btn");
  pillBtns.forEach(btn => {
    btn.addEventListener("click", () => {
      pillBtns.forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      currentFilterStatus = btn.getAttribute("data-status") || "all";
      loadRecords();
    });
  });

  // Year dropdown
  const yearSel = document.getElementById("year-filter-select");
  if (yearSel) {
    yearSel.addEventListener("change", (e) => {
      const val = e.target.value;
      selectedYearCycleId = val ? parseInt(val, 10) : null;
      loadRecords();
    });
  }
});

// ── Load available FY options into the year filter dropdown ──────────────────

function loadCyclesDropdown() {
  eel.get_all_cycles()((cycles) => {
    allCyclesList = Array.isArray(cycles) ? cycles : [];
    const sel = document.getElementById("year-filter-select");
    if (!sel) return;
    sel.innerHTML = '<option value="">Current Year</option>';
    allCyclesList.forEach(c => {
      const opt = document.createElement("option");
      opt.value = c.id;
      opt.textContent = `FY ${c.fy_label}${c.is_active ? " (Active)" : ""}`;
      sel.appendChild(opt);
    });
  });
}

function loadCycle() {
  eel.get_active_cycle()((cycle) => {
    activeCycle = cycle;
    const el = document.getElementById("cycle-banner");
    if (!el) return;
    if (!cycle) {
      el.textContent = "⚠️ No active tax cycle configured. Go to Settings → Tax Cycle Configuration.";
      el.style.background = "#FEF2F2";
      el.style.borderColor = "#FECACA";
      el.style.color = "#DC2626";
      return;
    }
    const months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
    const fromM = months[(cycle.collection_from_month || 1) - 1];
    const toM   = months[(cycle.collection_to_month || 3) - 1];
    let str = `📅 FY ${cycle.fy_label} · Collection: ${fromM}–${toM} · Tax due by ${formatDate(cycle.due_date)}`;
    el.textContent = str;
  });
}

function loadRecords() {
  // If a specific year is selected, load that year's records
  if (selectedYearCycleId) {
    loadRecordsByYear(selectedYearCycleId);
    return;
  }
  loadCurrentYearRecords();
}

// ── Load current active cycle records (default view) ─────────────────────────

function loadCurrentYearRecords() {
  const q = document.getElementById("search-input") ? document.getElementById("search-input").value.trim() : "";

  eel.get_all_residents(q, "all", "all", "name", "ASC")((residents) => {
    eel.get_active_cycle()((cycle) => {
      activeCycle = cycle;
      const resList = Array.isArray(residents) ? residents : [];
      const today = new Date(); today.setHours(0,0,0,0);
      const dueDt = cycle && cycle.due_date ? new Date(cycle.due_date) : null;
      if (dueDt) dueDt.setHours(0,0,0,0);

      // Overdue alert in top header
      const overdueList = resList.filter(r => r.payment_status === "unpaid" && dueDt && dueDt < today);
      const overdueAlert = document.getElementById("header-overdue-alert");
      const overdueCount = document.getElementById("header-overdue-count");
      if (overdueAlert && overdueCount) {
        if (overdueList.length > 0) {
          overdueCount.textContent = overdueList.length;
          overdueAlert.style.display = "flex";
        } else {
          overdueAlert.style.display = "none";
        }
      }

      // Filter by pill selection
      const filtered = resList.filter(r => {
        const isOverdue = r.payment_status === "unpaid" && dueDt && dueDt < today;
        if (currentFilterStatus === "paid") return r.payment_status === "paid";
        if (currentFilterStatus === "unpaid") return r.payment_status === "unpaid" && !isOverdue;
        if (currentFilterStatus === "overdue") return isOverdue;
        return true;
      });

      const container = document.getElementById("records-container");
      if (!container) return;

      if (!filtered.length) {
        container.innerHTML = `
          <div class="empty-state">
            <div class="empty-icon">📋</div>
            <div class="empty-title">No records found</div>
            <div class="empty-sub">Try adjusting your search filters or add a new record.</div>
          </div>
        `;
        return;
      }

      container.innerHTML = filtered.map(r => renderRecordItem(r, cycle)).join("");
    });
  });
}

// ── Load records for a specific historical year ───────────────────────────────

function loadRecordsByYear(cycleId) {
  const q = (document.getElementById("search-input") || {}).value || "";
  const qLower = q.trim().toLowerCase();

  eel.get_payments_by_year(cycleId)((result) => {
    const paid   = Array.isArray(result.paid)   ? result.paid   : [];
    const unpaid = Array.isArray(result.unpaid) ? result.unpaid : [];
    let all = [...paid, ...unpaid];

    // Apply search filter
    if (qLower) {
      all = all.filter(r =>
        (r.name || "").toLowerCase().includes(qLower) ||
        (r.property_id || "").toLowerCase().includes(qLower) ||
        (r.ward || "").toLowerCase().includes(qLower)
      );
    }

    // Apply status pill
    const today = new Date(); today.setHours(0,0,0,0);
    const cycleInfo = allCyclesList.find(c => c.id === cycleId);
    const dueDt = cycleInfo && cycleInfo.due_date ? new Date(cycleInfo.due_date) : null;
    if (dueDt) dueDt.setHours(0,0,0,0);

    const filtered = all.filter(r => {
      const isPaid = r.status === "paid";
      const isOverdue = !isPaid && dueDt && dueDt < today;
      if (currentFilterStatus === "paid") return isPaid;
      if (currentFilterStatus === "unpaid") return !isPaid && !isOverdue;
      if (currentFilterStatus === "overdue") return isOverdue;
      return true;
    });

    // Overdue header badge
    const overdueCount = all.filter(r => r.status !== "paid" && dueDt && dueDt < today).length;
    const overdueAlert = document.getElementById("header-overdue-alert");
    const overdueCountEl = document.getElementById("header-overdue-count");
    if (overdueAlert && overdueCountEl) {
      if (overdueCount > 0) { overdueCountEl.textContent = overdueCount; overdueAlert.style.display = "flex"; }
      else { overdueAlert.style.display = "none"; }
    }

    const container = document.getElementById("records-container");
    if (!container) return;

    if (!filtered.length) {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">📋</div>
          <div class="empty-title">No records found</div>
          <div class="empty-sub">No payment records match the selected criteria for this year.</div>
        </div>
      `;
      return;
    }

    // Render using the same card style, adapting yearly-record fields
    container.innerHTML = filtered.map(r => renderYearlyRecordItem(r, cycleInfo, dueDt, today)).join("");
  });
}

// ── Render a current-cycle record card ────────────────────────────────────────

function renderRecordItem(r, cycle) {
  const today = new Date(); today.setHours(0,0,0,0);
  const dueDt = cycle && cycle.due_date ? new Date(cycle.due_date) : null;
  if (dueDt) dueDt.setHours(0,0,0,0);
  const isOverdue = r.payment_status === "unpaid" && dueDt && dueDt < today;

  const isPaid = r.payment_status === "paid";
  const cardClass = isPaid ? "record-card paid" : isOverdue ? "record-card overdue" : "record-card";
  const displayStatus = isOverdue ? "overdue" : r.payment_status;

  const arrearsNote = (!isPaid && r.previous_due > 0)
    ? `<span style="font-size:11px; color:#B45309; background:#FEF3C7; padding:2px 6px; border-radius:4px; font-weight:600;">⚠ Arrears: ${formatCurrency(r.previous_due)} ${r.arrears_summary ? `(${r.arrears_summary})` : ''}</span>`
    : '';

  const amountDisplay = (!isPaid && r.previous_due > 0)
    ? `<div class="record-card-total" style="color:#991B1B;">${formatCurrency(r.total_due)}</div>
       <div style="font-size:10px; color:#6B7280; text-align:right;">Current: ${formatCurrency(r.current_amount || r.base_amount)} + Arrears: ${formatCurrency(r.previous_due)}</div>`
    : `<div class="record-card-total">${formatCurrency(r.total_due || r.base_amount)}</div>`;

  return `
    <div class="${cardClass}">
      <div class="record-card-info">
        <div class="flex-center gap-8" style="flex-wrap: wrap;">
          <span class="record-card-name">${r.name}</span>
          ${statusBadge(displayStatus)}
          ${arrearsNote}
        </div>
        <div class="record-card-meta">
          <span>📋 ${r.property_id}</span>
          ${r.ward ? `<span>🏘 ${r.ward}</span>` : ''}
          ${r.phone ? `<span>📞 ${r.phone}</span>` : ''}
          ${isPaid && r.paid_date ? `<span class="text-success">Paid: ${formatDate(r.paid_date)}</span>` : ''}
        </div>
      </div>
      <div class="record-card-amount">
        ${amountDisplay}
        <div class="record-card-actions">
          ${isPaid
            ? `<button class="btn btn-secondary btn-sm" onclick="handleMarkUnpaid(${r.id})">Mark Unpaid</button>`
            : `<button class="btn btn-success btn-sm" onclick="handleMarkPaid(${r.id})">✓ Mark Paid</button>`
          }
          <button class="btn btn-secondary btn-sm" onclick="handleSendReminder(${r.id})">🔔 Remind</button>
          <a href="add_record.html?id=${r.id}" class="btn btn-secondary btn-sm">✏ Edit</a>
          <button class="btn btn-danger btn-sm" onclick="handleDelete(${r.id})">✕</button>
        </div>
      </div>
    </div>
  `;
}

// ── Render a yearly-record card (same style, adapted fields) ─────────────────

function renderYearlyRecordItem(r, cycleInfo, dueDt, today) {
  const isPaid = r.status === "paid";
  const isOverdue = !isPaid && dueDt && dueDt < today;
  const cardClass = isPaid ? "record-card paid" : isOverdue ? "record-card overdue" : "record-card";
  const displayStatus = isPaid ? "paid" : isOverdue ? "overdue" : "unpaid";

  const prevDue = r.previous_due || 0;
  const totalDue = r.total_due || r.base_amount || 0;

  const arrearsNote = (!isPaid && prevDue > 0)
    ? `<span style="font-size:11px; color:#B45309; background:#FEF3C7; padding:2px 6px; border-radius:4px; font-weight:600;">⚠ Arrears: ${formatCurrency(prevDue)} ${r.arrears_summary ? `(${r.arrears_summary})` : ''}</span>`
    : '';

  const amountDisplay = (!isPaid && prevDue > 0)
    ? `<div class="record-card-total" style="color:#991B1B;">${formatCurrency(totalDue)}</div>
       <div style="font-size:10px; color:#6B7280; text-align:right;">Current: ${formatCurrency(r.base_amount)} + Arrears: ${formatCurrency(prevDue)}</div>`
    : `<div class="record-card-total">${formatCurrency(totalDue)}</div>`;

  const cycleId = cycleInfo ? cycleInfo.id : (r.cycle_id || 0);

  return `
    <div class="${cardClass}">
      <div class="record-card-info">
        <div class="flex-center gap-8" style="flex-wrap: wrap;">
          <span class="record-card-name">${r.name}</span>
          ${statusBadge(displayStatus)}
          ${arrearsNote}
        </div>
        <div class="record-card-meta">
          <span>📋 ${r.property_id}</span>
          ${r.ward ? `<span>🏘 ${r.ward}</span>` : ''}
          ${r.phone ? `<span>📞 ${r.phone}</span>` : ''}
          ${isPaid && r.paid_date ? `<span class="text-success">Paid: ${formatDate(r.paid_date)}</span>` : ''}
          ${r.carry_forward_fy_label ? `<span style="color:#B45309;">↩ Carry: FY ${r.carry_forward_fy_label}</span>` : ''}
        </div>
      </div>
      <div class="record-card-amount">
        ${amountDisplay}
        <div class="record-card-actions">
          ${isPaid
            ? `<button class="btn btn-secondary btn-sm" onclick="handleMarkPaidYear(${r.resident_id}, ${cycleId}, false)">Mark Unpaid</button>`
            : `<button class="btn btn-success btn-sm" onclick="handleMarkPaidYear(${r.resident_id}, ${cycleId}, true)">✓ Mark Paid</button>`
          }
          <button class="btn btn-secondary btn-sm" onclick="handleSendReminder(${r.resident_id})">🔔 Remind</button>
        </div>
      </div>
    </div>
  `;
}

// ── Action handlers ───────────────────────────────────────────────────────────

function handleMarkPaid(id) {
  if (!confirm("Mark this tax record as Paid?")) return;
  // Use cycle-aware API so it reflects in Yearly Records too
  eel.get_active_cycle()((cycle) => {
    const cycleId = cycle ? cycle.id : null;
    if (!cycleId) {
      showToast("No active cycle found", "error");
      return;
    }
    eel.mark_payment_paid_for_year(id, cycleId, "", 0)((res) => {
      if (res && res.success) {
        showToast("Marked as paid.");
        loadRecords();
      } else {
        showToast("Error: " + ((res && res.error) || "Failed"), "error");
      }
    });
  });
}

function handleMarkUnpaid(id) {
  if (!confirm("Revert this tax record to Unpaid?")) return;
  eel.get_active_cycle()((cycle) => {
    const cycleId = cycle ? cycle.id : null;
    if (!cycleId) {
      showToast("No active cycle found", "error");
      return;
    }
    eel.mark_payment_unpaid_for_year(id, cycleId)((res) => {
      if (res && res.success) {
        showToast("Reverted to unpaid.");
        loadRecords();
      } else {
        showToast("Error: " + ((res && res.error) || "Failed"), "error");
      }
    });
  });
}

function handleMarkPaidYear(residentId, cycleId, markPaid) {
  const msg = markPaid ? "Mark this resident as Paid for this year?" : "Revert to Unpaid for this year?";
  if (!confirm(msg)) return;
  if (markPaid) {
    eel.mark_payment_paid_for_year(residentId, cycleId, "", 0)((res) => {
      if (res && res.success) { showToast("Marked as paid."); loadRecords(); }
      else { showToast("Error: " + ((res && res.error) || "Failed"), "error"); }
    });
  } else {
    eel.mark_payment_unpaid_for_year(residentId, cycleId)((res) => {
      if (res && res.success) { showToast("Reverted to unpaid."); loadRecords(); }
      else { showToast("Error: " + ((res && res.error) || "Failed"), "error"); }
    });
  }
}

function handleDelete(id) {
  if (!confirm("Are you sure you want to delete this resident record?")) return;
  eel.delete_resident(id)((res) => {
    if (res && res.success) {
      showToast("Record deleted.");
      loadRecords();
    } else {
      showToast("Failed to delete: " + ((res && res.error) || "Failed"), "error");
    }
  });
}

function handleSendReminder(id) {
  if (!confirm("Send a reminder to this resident?")) return;
  eel.send_reminder_now(id, "pre_due", true)((res) => {
    if (res && res.status === "sent") {
      const isDry = res.marathi && res.marathi.dry_run;
      showToast(isDry ? "Reminder prepared (dry run mode)." : "Reminder sent successfully.");
    } else if (res && res.status === "skipped") {
      showToast("Reminder skipped: " + (res.reason || "already sent"), "info");
    } else {
      showToast("Failed to send reminder: " + ((res && (res.error || res.status)) || "Error"), "error");
    }
  });
}

function debounce(func, wait) {
  let timeout;
  return function executedFunction(...args) {
    const later = () => { clearTimeout(timeout); func(...args); };
    clearTimeout(timeout);
    timeout = setTimeout(later, wait);
  };
}
