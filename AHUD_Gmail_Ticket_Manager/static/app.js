const $ = s => document.querySelector(s);
const $$ = s => Array.from(document.querySelectorAll(s));

const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;"
}[c]));

const SUMMARY_REVOKE_THRESHOLD_SEC = 2 * 3600;
const DEFAULT_THRESHOLD_SEC = 5 * 3600;
const AGEING_RATIO = 0.25;
const AUTO_REFRESH_MS = 60000;
const LIVE_TICK_MS = 15000;

let currentUser = null;
let allTickets = [];
let smartQueueInfo = { mode: "unresolved", message: "", unresolved_count: 0, tickets: [] };
let activeAhudEmployees = [];
let pendingTransfers = [];
let dashboardData = null;
let serverOffsetMs = 0;
let activeQuickFilter = "all";
let sortState = { key: "priority", dir: "asc" };
let activeDrawerTicketId = null;
let activeDrawerTicketData = null;
let autoRefreshTimer = null;
let liveTickTimer = null;

// Background Gmail sync polling state
const SYNC_POLL_MS = 2500;
let activeSyncJobId = null;
let syncPollTimer = null;

// Workspace navigation & Calendar state
let activeWorkspace = "queue"; // queue, calendar, admin view tabs
let fullQueueMode = false;
let adminTicketView = false;
let assignmentExclusions = [];
let exclusionSearchSeq = 0;
const _initNow = new Date();
let calYear = _initNow.getFullYear();
let calMonth = _initNow.getMonth(); // 0-indexed
let calSummaryMap = new Map(); // "YYYY-MM-DD" -> summary object
let calLoadedMonthKey = null;
let calSummaryLoading = false;
let calSummaryError = null;
let calMode = "smart"; // "smart" | "calendar"
let calView = "month"; // "month" | "week" | "day"
let calSelectedDate = `${_initNow.getFullYear()}-${String(_initNow.getMonth() + 1).padStart(2, "0")}-${String(_initNow.getDate()).padStart(2, "0")}`;
let calHistoryTickets = [];
let calHistoryRange = { start: null, end: null };
let calHistoryLoading = false;
let calHistoryError = null;

// Independent loading states & request sequencing
let smartQueueLoading = false;
let smartQueueError = null;
let ticketsLoaded = false;
let smartReqSeq = 0;
let smartAbortCtrl = null;
let calSummarySeq = 0;
let calHistorySeq = 0;
let calHistoryAbortCtrl = null;
let dashboardReqSeq = 0;
let ticketsReqSeq = 0;

// --------------------------------------------------
// AUTH & SESSION (EXISTING AHUD MECHANISM)
// --------------------------------------------------

function getAhudToken() {
    try {
        return (localStorage.getItem("ahud_ticket_token") || "").trim();
    } catch {
        return "";
    }
}

function getAhudSessionEmail() {
    try {
        return (currentUser?.email || localStorage.getItem("ahud_ticket_user_email") || "").trim();
    } catch {
        return "";
    }
}

function getHubUrl() {
    const isLocal = window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1";
    return isLocal ? "http://127.0.0.1:5173/hub" : "/taskmanager/hub";
}

function showAuthGate(message) {
    const ws = $("#workspace");
    const gate = $("#authGate");
    const syncBtn = $("#syncBtn");
    const refreshBtn = $("#refreshBtn");
    const pill = $("#userScopePill");
    const backLink = $("#hubBackLink");

    if (ws) ws.style.display = "none";
    if (syncBtn) syncBtn.style.display = "none";
    if (refreshBtn) refreshBtn.style.display = "none";
    if (pill) pill.textContent = "Not signed in";
    if (gate) gate.style.display = "block";
    if (message && $("#authGateMsg")) $("#authGateMsg").textContent = message;
    if (backLink) backLink.href = getHubUrl();
    stopTimers();
}

function showWorkspace() {
    const ws = $("#workspace");
    const gate = $("#authGate");
    const syncBtn = $("#syncBtn");
    const refreshBtn = $("#refreshBtn");

    if (gate) gate.style.display = "none";
    if (ws) ws.style.display = "";
    if (syncBtn) syncBtn.style.display = "";
    if (refreshBtn) refreshBtn.style.display = "";
}

async function api(path, opts = {}) {
    const token = getAhudToken();
    const headers = {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(opts.headers || {})
    };
    const r = await fetch(path, {
        ...opts,
        headers
    });

    if (r.status === 401) {
        try {
            localStorage.removeItem("ahud_ticket_token");
        } catch { }
        const errText = await r.text();
        showAuthGate("Your AHUD session expired or is missing. Please open Ticket Manager from TASK-MANAGER-HIS.");
        throw new Error(errText || "Unauthorized");
    }

    if (!r.ok) throw new Error(await r.text());
    return r.json();
}

// --------------------------------------------------
// FORMATTING & TAT HELPERS
// --------------------------------------------------

function nowUtcMs() {
    return Date.now() + serverOffsetMs;
}

function formatDateTime(v) {
    if (!v) return "—";
    try {
        const dt = new Date(v);
        if (isNaN(dt.getTime())) return "—";
        return dt.toLocaleString(undefined, {
            month: "short",
            day: "numeric",
            hour: "2-digit",
            minute: "2-digit"
        });
    } catch {
        return "—";
    }
}

function formatDuration(totalSeconds) {
    if (totalSeconds === null || totalSeconds === undefined || isNaN(totalSeconds)) return "—";
    const s = Math.max(0, Math.floor(totalSeconds));
    const days = Math.floor(s / 86400);
    const hours = Math.floor((s % 86400) / 3600);
    const mins = Math.floor((s % 3600) / 60);

    if (days > 0) return `${days}d ${hours}h ${mins}m`;
    if (hours > 0) return `${hours}h ${mins}m`;
    if (mins > 0) return `${mins}m`;
    return `${s}s`;
}

function shortId(uuid) {
    return String(uuid || "").slice(0, 8);
}

function computeClientTat(t) {
    const isInfo = t.status === "informational" || t.category_key === "information" || t.tat_excluded;
    if (isInfo) {
        return {
            excluded: true,
            thresholdHours: null,
            thresholdSec: null,
            elapsedSec: null,
            remainingSec: null,
            overdueBySec: null,
            stopped: true,
            slaStatus: "informational",
            slaLabel: "Excluded (Info)",
            resolvedWithinSla: null,
        };
    }

    const isSR = t.category_key === "summary_revoke";
    const thresholdSec = isSR ? SUMMARY_REVOKE_THRESHOLD_SEC : DEFAULT_THRESHOLD_SEC;
    const thresholdHours = isSR ? 2 : 5;
    const receivedMs = Date.parse(t.received_at);

    if (t.status === "resolved") {
        // Use server-computed frozen duration when available so TAT remains stopped & persistent.
        let elapsedSec = t.tat_elapsed_seconds;
        if (elapsedSec === null || elapsedSec === undefined) {
            const endMs = Date.parse(t.tat_end_at || t.resolved_at || t.last_message_at || t.received_at);
            elapsedSec = (!isNaN(receivedMs) && !isNaN(endMs)) ? Math.max(0, Math.floor((endMs - receivedMs) / 1000)) : 0;
        }
        const within = elapsedSec <= thresholdSec;
        return {
            excluded: false,
            thresholdHours,
            thresholdSec,
            elapsedSec,
            remainingSec: Math.max(0, thresholdSec - elapsedSec),
            overdueBySec: Math.max(0, elapsedSec - thresholdSec),
            stopped: true,
            slaStatus: "resolved",
            slaLabel: within ? "Resolved (In SLA)" : "Resolved (Late)",
            resolvedWithinSla: within,
        };
    }

    const elapsedSec = !isNaN(receivedMs)
        ? Math.max(0, Math.floor((nowUtcMs() - receivedMs) / 1000))
        : (t.tat_elapsed_seconds || 0);
    const remainingSec = thresholdSec - elapsedSec;
    const overdueBySec = Math.max(0, elapsedSec - thresholdSec);

    let slaStatus = "within_sla";
    let slaLabel = "Within SLA";
    if (elapsedSec > thresholdSec) {
        slaStatus = "overdue";
        slaLabel = "Overdue";
    } else if (remainingSec <= thresholdSec * AGEING_RATIO) {
        slaStatus = "ageing";
        slaLabel = "Ageing";
    }

    return {
        excluded: false,
        thresholdHours,
        thresholdSec,
        elapsedSec,
        remainingSec: Math.max(0, remainingSec),
        overdueBySec,
        stopped: false,
        slaStatus,
        slaLabel,
        resolvedWithinSla: null,
    };
}

function categoryClass(t) {
    if (t.category_key === "information") {
        return "tag tag-information";
    }
    const sender = (t.sender || "").toLowerCase();
    if (
        sender.includes("no-reply") ||
        sender.includes("noreply") ||
        sender.includes("do-not-reply") ||
        sender.includes("donotreply")
    ) {
        return "tag tag-noreply";
    }
    return "tag";
}

function initialsFor(name) {
    const parts = String(name || "").trim().split(/\s+/).filter(Boolean);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return (parts[0] || "AH").slice(0, 2).toUpperCase();
}

function isAssignedToMe(t) {
    if (!currentUser) return false;
    const me = [currentUser.username, currentUser.email].filter(Boolean).map(x => String(x).toLowerCase());
    const aid = String(t.assignee_id || "").toLowerCase();
    return Boolean(aid) && me.includes(aid);
}

// --------------------------------------------------
// CALENDAR HELPERS
// --------------------------------------------------

function toIsoDate(dt) {
    const y = dt.getFullYear();
    const m = String(dt.getMonth() + 1).padStart(2, "0");
    const d = String(dt.getDate()).padStart(2, "0");
    return `${y}-${m}-${d}`;
}

function parseIsoDate(iso) {
    const [y, m, d] = String(iso || "").split("-").map(Number);
    return new Date(y, (m || 1) - 1, d || 1);
}

function monthKey(y, mZero) {
    return `${y}-${String(mZero + 1).padStart(2, "0")}`;
}

function getRangeForView(isoDate, view) {
    const d = parseIsoDate(isoDate);
    if (view === "week") {
        const start = new Date(d);
        start.setDate(d.getDate() - d.getDay()); // Sun..Sat
        const end = new Date(start);
        end.setDate(start.getDate() + 6);
        return { start: toIsoDate(start), end: toIsoDate(end) };
    }
    if (view === "month") {
        const start = new Date(d.getFullYear(), d.getMonth(), 1);
        const end = new Date(d.getFullYear(), d.getMonth() + 1, 0);
        return { start: toIsoDate(start), end: toIsoDate(end) };
    }
    return { start: isoDate, end: isoDate };
}

function formatReadableDate(iso) {
    try {
        return parseIsoDate(iso).toLocaleDateString(undefined, {
            weekday: "short",
            month: "short",
            day: "numeric",
            year: "numeric"
        });
    } catch {
        return iso;
    }
}

async function loadCalendarSummary(y = calYear, mZero = calMonth, { force = false } = {}) {
    const mk = monthKey(y, mZero);
    if (!force && calLoadedMonthKey === mk && !calSummaryError) {
        renderCalendarPage();
        return;
    }
    const seq = ++calSummarySeq;
    calSummaryLoading = true;
    calSummaryError = null;
    renderCalendarStatus();
    try {
        const res = await api(`api/calendar/summary?month=${encodeURIComponent(mk)}`);
        if (seq !== calSummarySeq) return; // Discard stale response
        calSummaryMap = new Map();
        for (const day of (res.days || [])) {
            calSummaryMap.set(day.date, day);
        }
        calLoadedMonthKey = mk;
        calSummaryLoading = false;
        renderCalendarStatus();
        renderCalendarPage();
    } catch (e) {
        if (seq !== calSummarySeq) return;
        calSummaryLoading = false;
        calSummaryError = e?.message || "Failed to load calendar summary.";
        renderCalendarStatus();
        console.error("Failed to load calendar summary:", e);
    }
}

function renderCalendarStatus() {
    const el = $("#calSummaryStatus");
    if (!el) return;
    if (calSummaryLoading) {
        el.style.display = "flex";
        el.className = "cal-inline-status";
        el.innerHTML = `<span>Loading calendar activity…</span>`;
    } else if (calSummaryError) {
        el.style.display = "flex";
        el.className = "cal-inline-status is-error";
        el.innerHTML = `<span>${esc(calSummaryError)}</span><button class="mini ghost-btn" type="button" onclick="loadCalendarSummary(calYear, calMonth, { force: true })">Retry</button>`;
    } else {
        el.style.display = "none";
        el.innerHTML = "";
    }
}

function switchWorkspace(target) {
    activeWorkspace = target;
    if (!["queue", "calendar", "ticket-queue", "admin-assignees", "admin-tickets", "admin-approvals"].includes(activeWorkspace)) activeWorkspace = "queue";
    if (activeWorkspace === "queue") { calMode = "smart"; fullQueueMode = false; adminTicketView = false; }
    if (activeWorkspace === "admin-tickets") { calMode = "smart"; fullQueueMode = false; adminTicketView = true; }
    if (activeWorkspace === "admin-assignees" || activeWorkspace === "admin-approvals") { fullQueueMode = false; adminTicketView = false; }
    if (activeWorkspace === "calendar") { fullQueueMode = false; adminTicketView = false; }
    if (activeWorkspace === "ticket-queue") { activeWorkspace = "queue"; calMode = "smart"; fullQueueMode = true; adminTicketView = false; }
    const ws = $("#workspace");
    const calWs = $("#calendarWorkspace");
    const navMap = {
        "#navQueueBtn": activeWorkspace === "queue" && !fullQueueMode,
        "#navTicketQueueBtn": activeWorkspace === "queue" && fullQueueMode,
        "#navCalendarBtn": activeWorkspace === "calendar",
        "#navAssigneesBtn": activeWorkspace === "admin-assignees",
        "#navAdminTicketsBtn": activeWorkspace === "admin-tickets",
        "#navApprovalsBtn": activeWorkspace === "admin-approvals",
    };
    if (ws) ws.style.display = activeWorkspace === "calendar" ? "none" : "";
    if (calWs) calWs.style.display = activeWorkspace === "calendar" ? "flex" : "none";
    Object.entries(navMap).forEach(([selector, selected]) => {
        const el = $(selector);
        if (el) { el.classList.toggle("active", selected); el.setAttribute("aria-current", selected ? "page" : "false"); }
    });
    const isAdmin = Boolean(currentUser?.is_admin);
    const workload = $("#workloadSection");
    const transfers = $("#transferSection");
    const ticketList = $("#ticketQueueSection");
    if (workload) workload.style.display = isAdmin && activeWorkspace === "admin-assignees" ? "" : "none";
    if (transfers) transfers.style.display = isAdmin && activeWorkspace === "admin-approvals" ? "" : "none";
    if (ticketList) ticketList.style.display = ["queue", "admin-tickets"].includes(activeWorkspace) ? "" : "none";
    if (!isAdmin && activeWorkspace.startsWith("admin-")) switchWorkspace("queue");

    if (activeWorkspace === "calendar") {
        // Lazy-load calendar without triggering Gmail sync or reloading dashboard.
        if (!calSelectedDate) calSelectedDate = toIsoDate(new Date(nowUtcMs()));
        loadCalendarSummary(calYear, calMonth);
        selectCalendarDate(calSelectedDate, calView, false);
    } else if (activeWorkspace === "admin-assignees") {
        loadAssignmentExclusions();
        renderWorkloadTable(dashboardData || {});
        renderTickets();
    } else {
        // Keep queue filters/sorting intact and simply ensure UI reflects latest state.
        renderCalendarBar();
        renderTickets();
        renderEmployeeFilterNotice();
    }
}

function renderCalendar() {
    // Kept as alias for dedicated full-page calendar rendering.
    renderCalendarPage();
}

function renderCalendarPage() {
    const content = $("#calPageContent");
    const label = $("#calPageMonthLabel");
    if (!content || !label) return;

    const firstOfMonth = new Date(calYear, calMonth, 1);
    if (calView === "week" && calSelectedDate) {
        const r = getRangeForView(calSelectedDate, "week");
        label.textContent = `${r.start} – ${r.end}`;
    } else if (calView === "day" && calSelectedDate) {
        label.textContent = formatReadableDate(calSelectedDate);
    } else {
        label.textContent = firstOfMonth.toLocaleDateString(undefined, { month: "long", year: "numeric" });
    }

    $$("#calendarWorkspace .cal-view-btn").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.calView === calView);
    });

    const todayIso = toIsoDate(new Date(nowUtcMs()));

    if (calView === "month") {
        const startDay = firstOfMonth.getDay();
        const daysInMonth = new Date(calYear, calMonth + 1, 0).getDate();
        const prevMonthDays = new Date(calYear, calMonth, 0).getDate();

        const cells = [];
        for (let i = startDay - 1; i >= 0; i--) {
            const dayNum = prevMonthDays - i;
            const dt = new Date(calYear, calMonth - 1, dayNum);
            cells.push({ dayNum, iso: toIsoDate(dt), outside: true });
        }
        for (let d = 1; d <= daysInMonth; d++) {
            const dt = new Date(calYear, calMonth, d);
            cells.push({ dayNum: d, iso: toIsoDate(dt), outside: false });
        }
        const rem = cells.length % 7;
        if (rem !== 0) {
            for (let d = 1; d <= 7 - rem; d++) {
                const dt = new Date(calYear, calMonth + 1, d);
                cells.push({ dayNum: d, iso: toIsoDate(dt), outside: true });
            }
        }

        const gridHtml = cells.map(c => {
            const info = calSummaryMap.get(c.iso);
            const classes = ["cal-full-cell"];
            if (c.outside) classes.push("is-outside");
            if (c.iso === todayIso) classes.push("is-today");
            if (c.iso === calSelectedDate) classes.push("is-selected");

            let badges = "";
            let totalBadge = "";
            if (info && info.total > 0) {
                totalBadge = `<span class="cal-cell-total">${info.total}</span>`;
                const parts = [];
                if (info.overdue > 0) parts.push(`<span class="cal-mini-pill cal-pill-overdue">${info.overdue} OD</span>`);
                if (info.ageing > 0) parts.push(`<span class="cal-mini-pill cal-pill-ageing">${info.ageing} AG</span>`);
                if (info.within_sla > 0) parts.push(`<span class="cal-mini-pill cal-pill-within">${info.within_sla} OK</span>`);
                if (info.resolved > 0) parts.push(`<span class="cal-mini-pill cal-pill-resolved">${info.resolved} RS</span>`);
                badges = `<div class="cal-cell-badges">${parts.join("")}</div>`;
            }

            return `<button type="button" class="${classes.join(" ")}" data-cal-date="${c.iso}" aria-label="${esc(c.iso)}">
                <div class="cal-cell-top"><span class="cal-cell-num">${c.dayNum}</span>${totalBadge}</div>
                ${badges}
            </button>`;
        }).join("");

        content.innerHTML = `
            <div class="cal-full-weekdays">
                <span>Sun</span><span>Mon</span><span>Tue</span><span>Wed</span><span>Thu</span><span>Fri</span><span>Sat</span>
            </div>
            <div class="cal-full-grid">${gridHtml}</div>
        `;
    } else if (calView === "week") {
        const range = getRangeForView(calSelectedDate || todayIso, "week");
        const startDt = parseIsoDate(range.start);
        const cols = [];
        for (let i = 0; i < 7; i++) {
            const dt = new Date(startDt);
            dt.setDate(startDt.getDate() + i);
            const iso = toIsoDate(dt);
            const info = calSummaryMap.get(iso);
            const dayName = dt.toLocaleDateString(undefined, { weekday: "short", day: "numeric" });
            const cls = ["cal-week-col"];
            if (iso === todayIso) cls.push("is-today");
            if (iso === calSelectedDate) cls.push("is-selected");
            let body = `<small class="section-note">No actionable tickets</small>`;
            if (info && info.total > 0) {
                const pills = [];
                if (info.overdue > 0) pills.push(`<span class="cal-mini-pill cal-pill-overdue">${info.overdue} Overdue</span>`);
                if (info.ageing > 0) pills.push(`<span class="cal-mini-pill cal-pill-ageing">${info.ageing} Ageing</span>`);
                if (info.within_sla > 0) pills.push(`<span class="cal-mini-pill cal-pill-within">${info.within_sla} Within</span>`);
                if (info.resolved > 0) pills.push(`<span class="cal-mini-pill cal-pill-resolved">${info.resolved} Resolved</span>`);
                body = `<div class="cal-cell-badges">${pills.join("")}</div>`;
            }
            cols.push(`<button type="button" class="${cls.join(" ")}" data-cal-date="${iso}">
                <div class="cal-week-head"><span>${esc(dayName)}</span><span>${info ? info.total : 0}</span></div>
                ${body}
            </button>`);
        }
        content.innerHTML = `<div class="cal-week-grid">${cols.join("")}</div>`;
    } else {
        // Day view renders ticket list directly inside main pane too.
        if (calHistoryLoading) {
            content.innerHTML = `<div class="cal-inline-status">Loading tickets for ${esc(calSelectedDate || todayIso)}…</div>`;
        } else if (calHistoryError) {
            content.innerHTML = `<div class="cal-inline-status is-error"><span>${esc(calHistoryError)}</span><button class="mini ghost-btn" type="button" onclick="selectCalendarDate('${esc(calSelectedDate || todayIso)}', 'day', false)">Retry</button></div>`;
        } else if (!calHistoryTickets.length) {
            content.innerHTML = `<p class="section-note">No tickets received on this date.</p>`;
        } else {
            content.innerHTML = `<div class="cal-detail-list">${calHistoryTickets.map(renderCalTicketCard).join("")}</div>`;
        }
    }

    renderCalendarDetailPanel();
}

function renderCalTicketCard(t) {
    const tat = computeClientTat(t);
    const info = t.status === "informational";
    return `<button type="button" class="cal-ticket-card" data-open-ticket="${esc(t.ticket_uuid)}">
        <strong>${esc(t.subject || "(No subject)")}</strong>
        <div class="cal-ticket-meta">
            <span>${esc(t.sender || "—")}</span>
            <span>·</span>
            <span>${esc(formatDateTime(t.received_at))}</span>
        </div>
        <div class="cal-ticket-meta">
            <span class="${categoryClass(t)}">${esc(t.category_name)}</span>
            <span class="status ${esc(t.status)}">${info ? "Information" : esc(t.status)}</span>
            ${renderSlaBadge(tat)}
            <span>${info ? "—" : esc(t.assignee_name || "Unassigned")}</span>
        </div>
    </button>`;
}

function renderCalendarDetailPanel() {
    const titleEl = $("#calDetailTitle");
    const countEl = $("#calDetailCount");
    const summaryEl = $("#calDetailSummary");
    const listEl = $("#calDetailList");
    if (!titleEl || !countEl || !summaryEl || !listEl) return;

    if (!calSelectedDate) {
        titleEl.textContent = "Select a date";
        countEl.textContent = "0";
        summaryEl.innerHTML = "";
        listEl.innerHTML = `<p class="section-note">Click any date in the calendar to view its tickets.</p>`;
        return;
    }

    if (calView === "week") {
        const r = getRangeForView(calSelectedDate, "week");
        titleEl.textContent = `${r.start} → ${r.end}`;
    } else if (calView === "month") {
        titleEl.textContent = new Date(calYear, calMonth, 1).toLocaleDateString(undefined, { month: "long", year: "numeric" });
    } else {
        titleEl.textContent = formatReadableDate(calSelectedDate);
    }

    countEl.textContent = String(calHistoryTickets.length);

    if (calHistoryLoading) {
        summaryEl.innerHTML = "";
        listEl.innerHTML = `<div class="cal-inline-status">Loading ticket history…</div>`;
        return;
    }
    if (calHistoryError) {
        summaryEl.innerHTML = "";
        listEl.innerHTML = `<div class="cal-inline-status is-error"><span>${esc(calHistoryError)}</span><button class="mini ghost-btn" type="button" onclick="selectCalendarDate('${esc(calSelectedDate)}', '${esc(calView)}', false)">Retry</button></div>`;
        return;
    }

    let od = 0, ag = 0, ok = 0, rs = 0;
    for (const t of calHistoryTickets) {
        const tat = computeClientTat(t);
        if (tat.slaStatus === "overdue") od++;
        else if (tat.slaStatus === "ageing") ag++;
        else if (tat.slaStatus === "within_sla") ok++;
        else if (tat.slaStatus === "resolved") rs++;
    }
    summaryEl.innerHTML = [
        od ? `<span class="cal-mini-pill cal-pill-overdue">${od} Overdue</span>` : "",
        ag ? `<span class="cal-mini-pill cal-pill-ageing">${ag} Ageing</span>` : "",
        ok ? `<span class="cal-mini-pill cal-pill-within">${ok} Within SLA</span>` : "",
        rs ? `<span class="cal-mini-pill cal-pill-resolved">${rs} Resolved</span>` : "",
    ].join("");

    if (!calHistoryTickets.length) {
        listEl.innerHTML = `<p class="section-note">No tickets received on this date.</p>`;
        return;
    }

    listEl.innerHTML = calHistoryTickets.map(renderCalTicketCard).join("");
}

async function selectCalendarDate(isoDate, view = calView, reloadMonth = false) {
    calView = view || "month";
    calSelectedDate = isoDate;
    const range = getRangeForView(isoDate, calView);
    calHistoryRange = range;
    calHistoryTickets = [];

    if (calHistoryAbortCtrl) {
        try { calHistoryAbortCtrl.abort(); } catch { }
    }
    calHistoryAbortCtrl = new AbortController();
    const seq = ++calHistorySeq;

    calHistoryLoading = true;
    calHistoryError = null;
    renderCalendarPage();

    try {
        const qs = range.start === range.end
            ? `date=${encodeURIComponent(range.start)}`
            : `date=${encodeURIComponent(range.start)}&end_date=${encodeURIComponent(range.end)}`;
        const [hist] = await Promise.all([
            api(`api/tickets/history?${qs}`, { signal: calHistoryAbortCtrl.signal }),
            reloadMonth ? loadCalendarSummary(calYear, calMonth, { force: true }) : Promise.resolve(),
        ]);
        if (seq !== calHistorySeq) return; // Discard stale response
        calHistoryTickets = Array.isArray(hist.tickets) ? hist.tickets : [];
        calHistoryLoading = false;
    } catch (e) {
        if (e?.name === "AbortError" || seq !== calHistorySeq) return;
        console.error("Failed to load history:", e);
        calHistoryTickets = [];
        calHistoryLoading = false;
        calHistoryError = e?.message || "Failed to load ticket history.";
    }

    renderCalendarPage();
    renderCalendarBar();
    if (activeWorkspace === "queue" && calMode === "calendar") renderTickets();
}

function returnToSmartQueue() {
    calMode = "smart";
    renderCalendarBar();
    renderTickets();
}

function renderCalendarBar() {
    const badge = $("#queueModeBadge");
    const note = $("#queueModeNote");
    const eyebrow = $("#queueEyebrow");
    const title = $("#queueTitle");
    const prevBtn = $("#calRangePrevBtn");
    const todayBtn = $("#calRangeTodayBtn");
    const nextBtn = $("#calRangeNextBtn");
    const backBtn = $("#backToQueueBtn");

    if (eyebrow) eyebrow.textContent = "WORKSPACE";
    if (title) title.textContent = "Ticket queue";
    if (prevBtn) prevBtn.style.display = "none";
    if (todayBtn) todayBtn.style.display = "none";
    if (nextBtn) nextBtn.style.display = "none";
    if (backBtn) backBtn.style.display = "none";

    if (badge) {
        if (adminTicketView) {
            badge.textContent = "Admin Ticket View";
            badge.className = "cal-mode-badge";
        } else if (fullQueueMode) {
            badge.textContent = "Ticket Queue";
            badge.className = "cal-mode-badge";
        } else if (smartQueueLoading) {
            badge.textContent = "Calculating…";
            badge.className = "cal-mode-badge";
        } else if (smartQueueError) {
            badge.textContent = "Smart queue error";
            badge.className = "cal-mode-badge is-history";
        } else if (smartQueueInfo.mode === "resolved_fallback") {
            badge.textContent = "2-Day Resolved";
            badge.className = "cal-mode-badge is-fallback";
        } else if (smartQueueInfo.mode === "empty") {
            badge.textContent = "All caught up";
            badge.className = "cal-mode-badge is-fallback";
        } else {
            badge.textContent = "Smart queue";
            badge.className = "cal-mode-badge";
        }
    }

    if (note) {
        if (adminTicketView) {
            note.textContent = "All tickets; use search and filters to narrow the list.";
        } else if (fullQueueMode) {
            note.textContent = "All tickets assigned to your account.";
        } else if (smartQueueLoading) {
            note.innerHTML = `Updating Smart Queue… (showing available tickets)`;
        } else if (smartQueueError) {
            note.innerHTML = `<span class="tat-overdue-text">${esc(smartQueueError)}</span> <button class="mini ghost-btn" type="button" onclick="loadSmartQueue()">Retry</button>`;
        } else {
            note.textContent = smartQueueInfo.message || "Showing unresolved actionable tickets.";
        }
    }
}

// --------------------------------------------------
// INDEPENDENT, NON-BLOCKING DATA LOADING
// --------------------------------------------------

async function loadTeamCoverage() {
    try {
        const emps = await api("api/employees");
        // Administrators must never be selectable ticket recipients.
        const active = (Array.isArray(emps) ? emps : []).filter(
            e => e.active && !e.is_admin && !["E001", "E002", "E003"].includes(e.employee_id)
        );
        activeAhudEmployees = active;
        populateEmployeeFilter();
    } catch { }
}

async function loadPendingTransfers() {
    if (!currentUser?.is_admin) {
        pendingTransfers = [];
        if ($("#transferSection")) $("#transferSection").style.display = "none";
        return;
    }
    try {
        const list = await api("api/transfer-requests");
        pendingTransfers = (Array.isArray(list) ? list : []).filter(r => r.status === "pending");
        renderPendingTransfers();
    } catch {
        pendingTransfers = [];
    }
}

async function loadAssignmentExclusions() {
    if (!currentUser?.is_admin) return;
    const rowsEl = $("#exclusionList");
    try {
        assignmentExclusions = await api("api/admin/assignment-exclusions");
        if (rowsEl) rowsEl.innerHTML = assignmentExclusions.length
            ? assignmentExclusions.map(emp => `<div class="exclusion-row"><div><strong>${esc(emp.display_name)}</strong><small>${esc(emp.employee_id)}</small></div><button class="mini btn-danger" type="button" onclick="removeAssignmentExclusion('${esc(emp.employee_id)}')">Remove</button></div>`).join("")
            : `<p class="section-note">No employees are excluded from automatic assignment.</p>`;
    } catch (e) {
        if (rowsEl) rowsEl.innerHTML = `<p class="section-note">Could not load exclusions: ${esc(e.message)}</p>`;
    }
}

async function searchExclusionEmployees(query = "") {
    const seq = ++exclusionSearchSeq;
    const target = $("#exclusionSearchResults");
    if (!target) return;
    target.innerHTML = `<p class="section-note">Searching active AHUD employees…</p>`;
    try {
        const rows = await api(`api/admin/assignment-exclusions/employees?q=${encodeURIComponent(query)}`);
        if (seq !== exclusionSearchSeq) return;
        const excluded = new Set(assignmentExclusions.map(emp => emp.employee_id));
        target.innerHTML = rows.length ? rows.map(emp => `
            <div class="exclusion-row"><div><strong>${esc(emp.display_name)}</strong><small>${esc(emp.employee_id)}</small></div>
            <button class="mini" type="button" ${excluded.has(emp.employee_id) ? "disabled" : ""} onclick="addAssignmentExclusion('${esc(emp.employee_id)}')">${excluded.has(emp.employee_id) ? "Excluded" : "Exclude"}</button></div>
        `).join("") : `<p class="section-note">No active employees match this search.</p>`;
    } catch (e) {
        if (seq === exclusionSearchSeq) target.innerHTML = `<p class="section-note">Search failed: ${esc(e.message)}</p>`;
    }
}

window.addAssignmentExclusion = async (employeeId) => {
    const status = $("#exclusionModalStatus");
    try {
        const result = await api(`api/admin/assignment-exclusions/${encodeURIComponent(employeeId)}`, { method: "POST" });
        if (status) status.textContent = result.message || "Employee added to exclusions.";
        await loadAssignmentExclusions();
        await searchExclusionEmployees($("#exclusionSearch")?.value || "");
    } catch (e) {
        if (status) status.textContent = `Could not add employee: ${e.message}`;
    }
};

window.removeAssignmentExclusion = async (employeeId) => {
    const status = $("#exclusionStatus");
    try {
        const result = await api(`api/admin/assignment-exclusions/${encodeURIComponent(employeeId)}`, { method: "DELETE" });
        if (status) status.textContent = result.message || "Employee removed from exclusions.";
        await loadAssignmentExclusions();
        if ($("#exclusionModal").style.display !== "none") await searchExclusionEmployees($("#exclusionSearch")?.value || "");
    } catch (e) {
        if (status) status.textContent = `Could not remove employee: ${e.message}`;
    }
};

async function loadDashboard() {
    const seq = ++dashboardReqSeq;
    try {
        const d = await api("api/dashboard");
        if (seq !== dashboardReqSeq) return;
        if (d.server_time) {
            const srvMs = Date.parse(d.server_time);
            if (!isNaN(srvMs)) serverOffsetMs = srvMs - Date.now();
        }
        dashboardData = d;
        applyRoleVisibility();
        renderOverview(d);
        renderWorkloadTable(d);
        const navCnt = $("#navQueueCount");
        if (navCnt) navCnt.textContent = String(d.open ?? 0);
        const refEl = $("#lastRefreshed");
        if (refEl) {
            refEl.textContent = "Updated " + new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
        }
    } catch (e) {
        if (seq === dashboardReqSeq) console.error("Dashboard load error:", e);
    }
}

async function loadAllTickets() {
    const seq = ++ticketsReqSeq;
    try {
        const tickets = await api("api/tickets?limit=500");
        if (seq !== ticketsReqSeq) return;
        allTickets = Array.isArray(tickets) ? tickets : [];
        ticketsLoaded = true;
        populateCategoryFilter();
        renderTickets();
        if (activeDrawerTicketId) {
            const updated = allTickets.find(t => t.ticket_uuid === activeDrawerTicketId)
                || calHistoryTickets.find(t => t.ticket_uuid === activeDrawerTicketId);
            if (updated) renderDrawerContent(updated);
        }
    } catch (e) {
        if (seq === ticketsReqSeq) console.error("Tickets load error:", e);
    }
}

async function loadSmartQueue() {
    if (smartAbortCtrl) {
        try { smartAbortCtrl.abort(); } catch { }
    }
    smartAbortCtrl = new AbortController();
    const seq = ++smartReqSeq;
    smartQueueLoading = true;
    smartQueueError = null;
    renderCalendarBar();

    try {
        const smart = await api("api/tickets/smart", { signal: smartAbortCtrl.signal });
        if (seq !== smartReqSeq) return;
        smartQueueInfo = smart || { mode: "unresolved", message: "", unresolved_count: 0, tickets: [] };
        smartQueueLoading = false;
        renderCalendarBar();
        renderTickets();
    } catch (e) {
        if (e?.name === "AbortError" || seq !== smartReqSeq) return;
        smartQueueLoading = false;
        smartQueueError = e?.message || "Failed to load Smart Queue.";
        renderCalendarBar();
        console.error("Smart queue load error:", e);
    }
}

window.loadSmartQueue = loadSmartQueue;
window.loadCalendarSummary = loadCalendarSummary;
window.selectCalendarDate = selectCalendarDate;

async function load({ silent = false } = {}) {
    // Launch every fetch independently so no slow API ever blocks the dashboard or ticket table.
    try {
        loadDashboard();
        loadAllTickets();
        loadSmartQueue();
        loadTeamCoverage();
        loadPendingTransfers();
        if (activeWorkspace === "calendar") {
            loadCalendarSummary(calYear, calMonth, { force: true });
            if (calSelectedDate) selectCalendarDate(calSelectedDate, calView, false);
        }
    } catch (e) {
        if (!silent) console.error(e);
    }
}

function applyRoleVisibility() {
    const isAdmin = Boolean(currentUser?.is_admin);
    const workloadSection = $("#workloadSection");
    const employeeFilter = $("#employeeFilter");
    const chipUnassigned = $("#chipUnassigned");
    const unassignedMetricRow = $("#unassignedMetricRow");
    const infoMetricRow = $("#infoMetricRow");
    const scopeBadge = $("#scopeBadge");
    const teamNote = $("#teamCoverageNote");

    if (workloadSection) workloadSection.style.display = isAdmin && activeWorkspace === "admin-assignees" ? "" : "none";
    const adminNav = $("#adminNavTabs");
    if (adminNav) adminNav.style.display = isAdmin ? "" : "none";
    if (employeeFilter) employeeFilter.style.display = isAdmin ? "" : "none";
    if (chipUnassigned) chipUnassigned.style.display = isAdmin ? "" : "none";
    if (unassignedMetricRow) unassignedMetricRow.style.display = isAdmin ? "" : "none";
    if (infoMetricRow) infoMetricRow.style.display = isAdmin ? "" : "none";
    if (scopeBadge) scopeBadge.textContent = isAdmin ? "ALL TICKETS" : "MY QUEUE";

    // Update quick filter label for non-admin users
    const myOpenBtn = document.querySelector('[data-quick="my_open"]');
    if (myOpenBtn) myOpenBtn.textContent = isAdmin ? "My Open" : "Open";
    renderEmployeeFilterNotice();
}

function populateCategoryFilter() {
    const sel = $("#categoryFilter");
    if (!sel) return;
    const current = sel.value;
    const cats = new Map();
    for (const t of allTickets) {
        if (t.category_key && !cats.has(t.category_key)) {
            cats.set(t.category_key, t.category_name || t.category_key);
        }
    }
    const sorted = Array.from(cats.entries()).sort((a, b) => a[1].localeCompare(b[1]));
    sel.innerHTML = `<option value="all">All categories</option>` +
        sorted.map(([k, name]) => `<option value="${esc(k)}">${esc(name)}</option>`).join("");
    if ([...sel.options].some(o => o.value === current)) sel.value = current;
}

function populateEmployeeFilter() {
    const sel = $("#employeeFilter");
    if (!sel || !currentUser?.is_admin) return;
    const current = sel.value;
    const opts = [
        `<option value="all">All employees</option>`,
        `<option value="__unassigned__">Unassigned</option>`,
        ...activeAhudEmployees.map(e => `<option value="${esc(e.employee_id)}">${esc(e.display_name)}</option>`),
    ];
    sel.innerHTML = opts.join("");
    if ([...sel.options].some(o => o.value === current)) sel.value = current;
}

// --------------------------------------------------
// RENDER OVERVIEW (CONSOLIDATED LEFT CARD)
// --------------------------------------------------

function renderOverview(d) {
    // The Operations Overview panel was removed from the workspace UI.
    // Keep this callback harmless for existing overview payloads.
    if (!$("#openCount")) return;
    $("#openCount").textContent = d.open;
    $("#totalCount").textContent = d.total;
    $("#resolvedCount").textContent = d.resolved;
    $("#rate").textContent = d.resolution_rate + "%";
    $("#rateLabel").textContent = d.resolution_rate + "% rate";
    $("#totalLabel").textContent = d.total + " actionable";
    $("#overdueCount").textContent = d.overdue ?? 0;
    $("#srOverdueNote").textContent = `${d.summary_revoke_overdue ?? 0} Summary/Revoke`;
    $("#ageingCount").textContent = d.ageing ?? 0;
    $("#withinSlaCount").textContent = d.within_sla ?? 0;
    $("#unassignedCount").textContent = d.unassigned ?? 0;
    $("#infoCount").textContent = d.informational ?? 0;
    $("#avgTatValue").textContent = formatDuration(d.avg_tat_seconds);

    if (d.oldest_open_elapsed_seconds !== null && d.oldest_open_elapsed_seconds !== undefined) {
        $("#oldestOpenValue").textContent = formatDuration(d.oldest_open_elapsed_seconds);
        $("#oldestOpenValue").title = d.oldest_open_subject || "";
    } else {
        $("#oldestOpenValue").textContent = "—";
        $("#oldestOpenValue").title = "";
    }

    const total = Math.max(1, d.total);
    $("#openBar").style.width = ((d.open / total) * 100) + "%";
    $("#resolvedBar").style.width = ((d.resolved / total) * 100) + "%";

    const categoriesEl = $("#categories");
    if (categoriesEl) {
        categoriesEl.innerHTML = (d.categories || []).map(c =>
            `<div class="catrow">
                <span>${esc(c.name)}</span>
                <b>${c.count}</b>
            </div>`
        ).join("") || `<small class="section-note">No categories yet.</small>`;
    }

    const latestEl = $("#latest");
    if (latestEl) {
        latestEl.innerHTML = (d.latest || []).slice(0, 4).map(t =>
            `<div class="activityitem" onclick="openTicketDrawer('${esc(t.ticket_uuid)}')">
                ${esc(t.subject)}
                <small>${esc(t.category_name)} · ${esc(t.status === "informational" ? "Information" : t.status)}</small>
            </div>`
        ).join("") || `<small class="section-note">No recent activity.</small>`;
    }
}

// --------------------------------------------------
// RENDER ADMIN WORKLOAD TABLE
// --------------------------------------------------

function renderWorkloadTable(d) {
    if (!currentUser?.is_admin) return;
    const rowsEl = $("#workloadRows");
    const avgPill = $("#teamAvgOpenPill");
    if (!rowsEl) return;

    if (avgPill) avgPill.textContent = `Avg open: ${d.team_avg_open ?? 0}`;
    const list = Array.isArray(d.employees_workload) ? d.employees_workload : [];
    const selectedEmp = $("#employeeFilter")?.value || "all";

    if (!list.length) {
        rowsEl.innerHTML = `<tr><td colspan="8">No employee workload data available.</td></tr>`;
        return;
    }

    rowsEl.innerHTML = list.map(emp => {
        const balanceLabel = emp.employee_id === "__unassigned__"
            ? "Unassigned"
            : emp.imbalance_status === "high"
                ? "High load"
                : emp.imbalance_status === "low"
                    ? "Low load"
                    : "Balanced";
        const balanceCls = emp.employee_id === "__unassigned__"
            ? "balance-badge balance-low"
            : `balance-badge balance-${esc(emp.imbalance_status || "balanced")}`;
        const isSel = selectedEmp === emp.employee_id ? "is-selected" : "";
        const oldestTxt = emp.oldest_open_elapsed_seconds !== null && emp.oldest_open_elapsed_seconds !== undefined
            ? `${formatDuration(emp.oldest_open_elapsed_seconds)}`
            : "—";

        return `
        <tr class="workload-row ${isSel}" onclick="filterByEmployee('${esc(emp.employee_id)}')" title="Click to filter tickets by ${esc(emp.display_name)}">
            <td><strong>${esc(emp.display_name)}</strong>${!emp.active && emp.employee_id !== "__unassigned__" ? ` <span class="muted">inactive</span>` : ""}</td>
            <td><span class="${balanceCls}">${balanceLabel}</span></td>
            <td>${emp.assigned}</td>
            <td><b>${emp.open}</b></td>
            <td>${emp.resolved}</td>
            <td>${emp.overdue > 0 ? `<span class="tat-overdue-text">● ${emp.overdue}</span>` : "0"}</td>
            <td>${formatDuration(emp.avg_tat_seconds)}</td>
            <td title="${esc(emp.oldest_open_subject || "")}">${oldestTxt}</td>
        </tr>`;
    }).join("");
}

window.filterByEmployee = (employeeId) => {
    const sel = $("#employeeFilter");
    if (!sel) return;
    if (![...sel.options].some(option => option.value === employeeId)) {
        const workload = (dashboardData?.employees_workload || []).find(emp => emp.employee_id === employeeId);
        if (workload) sel.add(new Option(workload.display_name, employeeId));
    }
    sel.value = employeeId;
    renderWorkloadTable(dashboardData || {});
    switchWorkspace("admin-tickets");
    renderEmployeeFilterNotice();
    renderTickets();
};

function renderEmployeeFilterNotice() {
    const notice = $("#employeeFilterNotice");
    const sel = $("#employeeFilter");
    const text = $("#activeEmployeeFilterText");
    const id = sel?.value || "all";
    if (!notice || !currentUser?.is_admin) return;
    notice.style.display = activeWorkspace === "admin-tickets" && id !== "all" ? "flex" : "none";
    if (text && id !== "all") text.textContent = `Employee filter: ${sel.options[sel.selectedIndex]?.text || id} (${id})`;
}

// --------------------------------------------------
// RENDER ADMIN PENDING TRANSFER REQUESTS
// --------------------------------------------------

function renderPendingTransfers() {
    const sec = $("#transferSection");
    const listEl = $("#transferList");
    const countEl = $("#pendingTransferCount");
    if (!sec || !listEl || !currentUser?.is_admin) return;

    if (countEl) countEl.textContent = String(pendingTransfers.length);
    const navCount = $("#navApprovalCount");
    if (navCount) navCount.textContent = String(pendingTransfers.length);
    if (!pendingTransfers.length) {
        listEl.innerHTML = `<p class="section-note">No pending transfer requests.</p>`;
        return;
    }

    const empName = (id) => {
        if (!id) return "Unspecified";
        const found = activeAhudEmployees.find(e => e.employee_id === id);
        return found ? found.display_name : id;
    };

    listEl.innerHTML = pendingTransfers.map(tr => `
        <div class="transfer-item">
            <div>
                <b>Ticket ${esc(shortId(tr.ticket_uuid))}</b> · requested by <b>${esc(tr.requester_id)}</b> → <b>${esc(empName(tr.requested_employee_id))}</b>
                <span class="muted">${esc(tr.reason)}</span>
            </div>
            <div class="transfer-actions">
                <button class="mini" type="button" onclick="openTicketDrawer('${esc(tr.ticket_uuid)}')">View</button>
                <button class="mini" type="button" onclick="decideTransfer(${tr.id}, 'approve')">Approve</button>
                <button class="mini btn-danger" type="button" onclick="decideTransfer(${tr.id}, 'reject')">Reject</button>
            </div>
        </div>
    `).join("");
}

// --------------------------------------------------
// FILTERING, SORTING & RENDERING TICKET TABLE
// --------------------------------------------------

function prioritySortCompare(a, b) {
    // 1. Overdue Summary / Revoke
    // 2. Other overdue tickets
    // 3. Open tickets closest to threshold
    // 4. Oldest open tickets
    // 5. Resolved tickets
    // 6. Informational tickets
    const rank = (t, tat) => {
        if (tat.excluded) return 5;
        if (t.status === "resolved") return 4;
        if (tat.slaStatus === "overdue" && t.category_key === "summary_revoke") return 0;
        if (tat.slaStatus === "overdue") return 1;
        if (tat.slaStatus === "ageing") return 2;
        return 3;
    };

    const ra = rank(a.t, a.tat);
    const rb = rank(b.t, b.tat);
    if (ra !== rb) return ra - rb;

    if (ra === 0 || ra === 1) {
        // Most overdue first
        return (b.tat.overdueBySec - a.tat.overdueBySec) || (b.tat.elapsedSec - a.tat.elapsedSec);
    }
    if (ra === 2) {
        // Closest to threshold first
        return (a.tat.remainingSec - b.tat.remainingSec) || (b.tat.elapsedSec - a.tat.elapsedSec);
    }
    if (ra === 3) {
        // Closest to threshold, then oldest open
        return (a.tat.remainingSec - b.tat.remainingSec) || (Date.parse(a.t.received_at) - Date.parse(b.t.received_at));
    }
    // Resolved or Informational: newest received first
    return Date.parse(b.t.received_at) - Date.parse(a.t.received_at);
}

function getFilteredSortedTickets() {
    const q = ($("#search")?.value || "").trim().toLowerCase();
    const catFilter = $("#categoryFilter")?.value || "all";
    const statusFilter = $("#status")?.value || "all";
    const empFilter = $("#employeeFilter")?.value || "all";
    const ageingFilter = $("#ageingFilter")?.value || "all";

    let sourceList;
    if (adminTicketView || fullQueueMode) {
        sourceList = allTickets;
    } else if (calMode === "calendar") {
        // Historical date/week/month view overrides default smart queue visibility.
        sourceList = calHistoryTickets;
    } else if (
        activeQuickFilter === "resolved" ||
        statusFilter === "resolved" ||
        statusFilter === "informational" ||
        ageingFilter === "resolved" ||
        ageingFilter === "informational"
    ) {
        // Explicit filter for resolved/informational inspects full authorized list.
        sourceList = allTickets;
    } else if (
        smartQueueLoading ||
        smartQueueError ||
        !smartQueueInfo.server_time
    ) {
        // Show available tickets immediately while Smart Queue calculates or if it fails.
        sourceList = allTickets;
    } else {
        // Smart default queue: all unresolved tickets, else last 2 days resolved fallback.
        sourceList = Array.isArray(smartQueueInfo.tickets) ? smartQueueInfo.tickets : allTickets;
    }

    let items = sourceList.map(t => ({ t, tat: computeClientTat(t) }));

    // Quick filter
    if (activeQuickFilter === "my_open") {
        items = items.filter(({ t }) => {
            if (t.status !== "open") return false;
            return currentUser?.is_admin ? isAssignedToMe(t) : true;
        });
    } else if (activeQuickFilter === "ageing") {
        items = items.filter(({ tat }) => tat.slaStatus === "ageing");
    } else if (activeQuickFilter === "overdue") {
        items = items.filter(({ tat }) => tat.slaStatus === "overdue");
    } else if (activeQuickFilter === "unassigned") {
        items = items.filter(({ t, tat }) => !tat.excluded && t.status === "open" && !t.assignee_id);
    } else if (activeQuickFilter === "resolved") {
        items = items.filter(({ t }) => t.status === "resolved");
    }

    // Dropdown filters
    if (catFilter !== "all") {
        items = items.filter(({ t }) => t.category_key === catFilter);
    }
    if (statusFilter !== "all") {
        items = items.filter(({ t }) => t.status === statusFilter);
    }
    if (currentUser?.is_admin && empFilter !== "all") {
        if (empFilter === "__unassigned__") {
            items = items.filter(({ t }) => !t.assignee_id);
        } else {
            items = items.filter(({ t }) => t.assignee_id === empFilter);
        }
    }
    if (ageingFilter !== "all") {
        if (ageingFilter === "overdue_sr") {
            items = items.filter(({ t, tat }) => tat.slaStatus === "overdue" && t.category_key === "summary_revoke");
        } else {
            items = items.filter(({ tat }) => tat.slaStatus === ageingFilter);
        }
    }

    // Text search across ID, subject, sender, thread, assignee, category
    if (q) {
        items = items.filter(({ t }) => {
            const hay = [
                t.ticket_uuid,
                t.subject,
                t.sender,
                t.provider_thread_id,
                t.category_name,
                t.assignee_name,
            ].join(" ").toLowerCase();
            return hay.includes(q);
        });
    }

    // Sorting
    const { key, dir } = sortState;
    const mul = dir === "desc" ? -1 : 1;

    items.sort((a, b) => {
        if (key === "priority") return prioritySortCompare(a, b);
        if (key === "received_at") return mul * (Date.parse(a.t.received_at) - Date.parse(b.t.received_at));
        if (key === "tat_elapsed_seconds") {
            const va = a.tat.excluded ? -1 : (a.tat.elapsedSec ?? 0);
            const vb = b.tat.excluded ? -1 : (b.tat.elapsedSec ?? 0);
            return mul * (va - vb);
        }
        if (key === "sla_status") {
            const order = { overdue: 0, ageing: 1, within_sla: 2, resolved: 3, informational: 4 };
            return mul * ((order[a.tat.slaStatus] ?? 9) - (order[b.tat.slaStatus] ?? 9));
        }
        const sa = String(a.t[key] ?? "").toLowerCase();
        const sb = String(b.t[key] ?? "").toLowerCase();
        return mul * sa.localeCompare(sb);
    });

    return items;
}

function renderTatCell(tat) {
    if (tat.excluded) {
        return `<span class="muted">Excluded (Info)</span>`;
    }
    if (tat.stopped) {
        return `<div class="tat-primary">${formatDuration(tat.elapsedSec)}</div>
                <span class="muted">Final · ${tat.thresholdHours}h SLA</span>`;
    }
    if (tat.slaStatus === "overdue") {
        return `<div class="tat-primary tat-overdue-text">
                    <span class="tat-overdue-dot" aria-hidden="true"></span>
                    <span>${formatDuration(tat.elapsedSec)}</span>
                </div>
                <span class="muted tat-overdue-text">+${formatDuration(tat.overdueBySec)} over ${tat.thresholdHours}h</span>`;
    }
    if (tat.slaStatus === "ageing") {
        return `<div class="tat-primary">
                    <span class="tat-ageing-dot" aria-hidden="true"></span>
                    <span>${formatDuration(tat.elapsedSec)}</span>
                </div>
                <span class="muted">${formatDuration(tat.remainingSec)} left (${tat.thresholdHours}h)</span>`;
    }
    return `<div class="tat-primary">${formatDuration(tat.elapsedSec)}</div>
            <span class="muted">${formatDuration(tat.remainingSec)} left (${tat.thresholdHours}h)</span>`;
}

function renderSlaBadge(tat) {
    if (tat.slaStatus === "overdue") {
        return `<span class="sla-badge sla-overdue" role="status" aria-label="Overdue SLA">● Overdue</span>`;
    }
    if (tat.slaStatus === "ageing") {
        return `<span class="sla-badge sla-ageing" role="status" aria-label="Ageing, near SLA threshold">▲ Ageing</span>`;
    }
    if (tat.slaStatus === "within_sla") {
        return `<span class="sla-badge sla-within_sla" aria-label="Within SLA">Within SLA</span>`;
    }
    if (tat.slaStatus === "resolved") {
        return `<span class="sla-badge sla-resolved" aria-label="${esc(tat.slaLabel)}">${esc(tat.slaLabel)}</span>`;
    }
    return `<span class="sla-badge sla-informational" aria-label="Excluded from SLA">Info (N/A)</span>`;
}

function renderAssigneeCell(t, informational) {
    if (informational) return "—";
    if (!currentUser?.is_admin) {
        return esc(t.assignee_name || t.assignee_id || "Unassigned");
    }
    const curId = t.assignee_id || "";
    const hasCur = activeAhudEmployees.some(e => e.employee_id === curId);
    const opts = [
        ...(!curId ? [`<option value="" selected>Unassigned</option>`] : []),
        ...(curId && !hasCur ? [`<option value="${esc(curId)}" selected>${esc(t.assignee_name || curId)}</option>`] : []),
        ...activeAhudEmployees.map(e => `<option value="${esc(e.employee_id)}" ${e.employee_id === curId ? "selected" : ""}>${esc(e.display_name)}</option>`),
    ].join("");
    return `<select class="owner-select" aria-label="Assign owner for ticket ${esc(shortId(t.ticket_uuid))}" onchange="changeTicketOwner('${esc(t.ticket_uuid)}', this.value)">${opts}</select>`;
}

function renderTickets() {
    const items = getFilteredSortedTickets();
    const countEl = $("#visibleTicketCount");
    if (countEl) countEl.textContent = String(items.length);

    // Update header sort indicators
    $$(".ticket-table th.sortable").forEach(th => {
        th.classList.remove("sort-asc", "sort-desc");
        if (th.dataset.sort === sortState.key) {
            th.classList.add(sortState.dir === "desc" ? "sort-desc" : "sort-asc");
        }
    });

    const emptyMsg = (calMode === "smart" && smartQueueInfo.mode === "empty" && !($("#search")?.value || "").trim() && activeQuickFilter === "all")
        ? "No pending tickets. All caught up!"
        : "No tickets match these filters.";

    $("#ticketRows").innerHTML = items.map(({ t, tat }) => {
        const informational = t.status === "informational";
        const rowCls = tat.slaStatus === "overdue"
            ? "ticket-row-overdue"
            : tat.slaStatus === "ageing"
                ? "ticket-row-ageing"
                : "";

        return `
        <tr class="${rowCls}">
            <td class="id-cell" title="${esc(t.ticket_uuid)}">
                <button class="subject-link" type="button" onclick="openTicketDrawer('${esc(t.ticket_uuid)}')">${esc(shortId(t.ticket_uuid))}</button>
                <span class="muted">th:${esc(t.provider_thread_id).slice(0, 10)}</span>
            </td>
            <td class="subject-cell">
                <button class="subject-link" type="button" onclick="openTicketDrawer('${esc(t.ticket_uuid)}')">${esc(t.subject)}</button>
            </td>
            <td class="sender-cell" title="${esc(t.sender)}">${esc(t.sender)}</td>
            <td>
                <span class="${categoryClass(t)}">${esc(t.category_name)}</span>
            </td>
            <td>${renderAssigneeCell(t, informational)}</td>
            <td class="id-cell">${formatDateTime(t.received_at)}</td>
            <td class="tat-cell">${renderTatCell(tat)}</td>
            <td>${renderSlaBadge(tat)}</td>
            <td>
                <span class="status ${esc(t.status)}">${informational ? "Information" : esc(t.status)}</span>
                ${t.status === "resolved" && t.resolved_by_email ? `<span class="muted">by ${esc(t.resolved_by_email)}</span>` : ""}
            </td>
            <td>
                <div class="action-group">
                    <button class="mini ghost-btn" type="button" onclick="openTicketDrawer('${esc(t.ticket_uuid)}')">Details</button>
                    ${informational
                ? `<span class="no-action">Info only</span>`
                : `<button class="mini" type="button" onclick="toggleStatus('${esc(t.ticket_uuid)}','${esc(t.status)}')">${t.status === "open" ? "Resolve" : "Reopen"}</button>`
            }
                </div>
            </td>
        </tr>`;
    }).join("") || `
        <tr><td colspan="10">${emptyMsg}</td></tr>
    `;
}

// --------------------------------------------------
// TICKET DETAIL DRAWER
// --------------------------------------------------

window.openTicketDrawer = async (ticketUuid) => {
    activeDrawerTicketId = ticketUuid;
    activeDrawerTicketData = null;
    const drawer = $("#ticketDrawer");
    const backdrop = $("#drawerBackdrop");
    if (drawer) drawer.style.display = "flex";
    if (backdrop) backdrop.style.display = "block";

    const cached = allTickets.find(t => t.ticket_uuid === ticketUuid);
    if (cached) renderDrawerContent(cached);

    try {
        const fresh = await api(`api/tickets/${ticketUuid}`);
        if (activeDrawerTicketId === ticketUuid) renderDrawerContent(fresh);
    } catch (e) {
        if (!cached) {
            $("#drawerBody").innerHTML = `<div class="drawer-card">Failed to load ticket: ${esc(e.message)}</div>`;
        }
    }
};

function closeTicketDrawer() {
    activeDrawerTicketId = null;
    activeDrawerTicketData = null;
    if ($("#ticketDrawer")) $("#ticketDrawer").style.display = "none";
    if ($("#drawerBackdrop")) $("#drawerBackdrop").style.display = "none";
}

function renderDrawerContent(t) {
    if (activeDrawerTicketId && activeDrawerTicketId === t.ticket_uuid) {
        activeDrawerTicketData = {
            ...(activeDrawerTicketData || {}),
            ...t,
            email_data: t.email_data ?? activeDrawerTicketData?.email_data,
            email_summary: t.email_summary ?? activeDrawerTicketData?.email_summary ?? null,
            summary_status: t.summary_status ?? activeDrawerTicketData?.summary_status ?? "pending",
        };
        t = activeDrawerTicketData;
    }
    const tat = computeClientTat(t);
    const informational = t.status === "informational";
    const emailData = t.email_data || {};
    const bodyText = emailData.body || emailData.snippet || "No email body available.";
    const history = Array.isArray(emailData.message_history) ? emailData.message_history : [];
    const ticketTransfers = pendingTransfers.filter(tr => tr.ticket_uuid === t.ticket_uuid);

    $("#drawerTicketId").textContent = `TICKET · ${shortId(t.ticket_uuid)} · THREAD ${String(t.provider_thread_id || "").slice(0, 12)}`;
    $("#drawerTitle").textContent = t.subject || "(No subject)";

    const ownerOptions = activeAhudEmployees.map(e =>
        `<option value="${esc(e.employee_id)}" ${e.employee_id === t.assignee_id ? "selected" : ""}>${esc(e.display_name)}</option>`
    ).join("");

    const transferOptions = `<option value="">Any active employee (admin decides)</option>` +
        activeAhudEmployees.map(e => `<option value="${esc(e.employee_id)}">${esc(e.display_name)}</option>`).join("");

    $("#drawerBody").innerHTML = `
        <div class="drawer-card">
            <h4>Metadata &amp; SLA</h4>
            <div class="meta-grid">
                <div><label>Classification</label><span class="${categoryClass(t)}">${esc(t.category_name)}</span></div>
                <div><label>Status</label><span class="status ${esc(t.status)}">${informational ? "Information" : esc(t.status)}</span></div>
                <div><label>Sender</label><span>${esc(t.sender)}</span></div>
                <div><label>Assigned to</label><span>${informational ? "—" : esc(t.assignee_name || "Unassigned")}</span></div>
                <div><label>Received at</label><span>${formatDateTime(t.received_at)}</span></div>
                <div><label>Last message</label><span>${formatDateTime(t.last_message_at)}</span></div>
                <div><label>TAT / Age</label><span>${tat.excluded ? "Excluded (Info)" : formatDuration(tat.elapsedSec)}</span></div>
                <div><label>SLA Status</label>${renderSlaBadge(tat)}</div>
                ${tat.excluded ? "" : `<div><label>Threshold</label><span>${tat.thresholdHours} hours</span></div>`}
                ${!tat.excluded && !tat.stopped ? `<div><label>${tat.slaStatus === "overdue" ? "Overdue by" : "Remaining"}</label><span class="${tat.slaStatus === "overdue" ? "tat-overdue-text" : ""}">${formatDuration(tat.slaStatus === "overdue" ? tat.overdueBySec : tat.remainingSec)}</span></div>` : ""}
                ${t.resolved_at ? `<div><label>Resolved at</label><span>${formatDateTime(t.resolved_at)}</span></div>` : ""}
                ${t.resolved_by_email ? `<div><label>Resolved by</label><span>${esc(t.resolved_by_email)}</span></div>` : ""}
                <div><label>Resolution mode</label><span>${esc(t.resolution_mode)}</span></div>
                <div><label>Ticket UUID</label><span style="font-size:10.5px;word-break:break-all;">${esc(t.ticket_uuid)}</span></div>
            </div>
            ${t.auto_resolution_reason ? `<p class="section-note"><b>Auto-resolution:</b> ${esc(t.auto_resolution_reason)}</p>` : ""}
        </div>

        ${!informational ? `
        <div class="drawer-card">
            <h4>Actions</h4>
            <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:${currentUser?.is_admin ? "12px" : "0"};">
                <button class="mini" type="button" onclick="toggleStatus('${esc(t.ticket_uuid)}','${esc(t.status)}')">
                    ${t.status === "open" ? "Mark Resolved" : "Reopen Ticket"}
                </button>
            </div>
            ${currentUser?.is_admin ? `
            <div class="drawer-form">
                <label class="muted">Admin Reassign Employee (TAT persists from original received time)</label>
                <div style="display:flex;gap:8px;flex-wrap:wrap;">
                    <select id="drawerAssigneeSelect" style="flex:1;min-width:180px;">${ownerOptions}</select>
                    <button class="mini" type="button" onclick="reassignFromDrawer('${esc(t.ticket_uuid)}')">Reassign</button>
                </div>
            </div>` : `
            <form class="drawer-form" style="margin-top:12px;" onsubmit="submitTransferRequest(event, '${esc(t.ticket_uuid)}')">
                <label class="muted">Request transfer (requires admin approval)</label>
                <select id="transferTargetSelect">${transferOptions}</select>
                <textarea id="transferReasonInput" rows="2" minlength="3" required placeholder="Reason for transfer request…"></textarea>
                <button class="mini" type="submit" style="align-self:flex-start;">Submit transfer request</button>
            </form>`}
        </div>` : ""}

        ${currentUser?.is_admin && ticketTransfers.length ? `
        <div class="drawer-card">
            <h4>Pending Transfer Requests (${ticketTransfers.length})</h4>
            ${ticketTransfers.map(tr => `
                <div class="transfer-item" style="margin-bottom:6px;">
                    <div>
                        <b>${esc(tr.requester_id)}</b> → <b>${esc(tr.requested_employee_id || "Unspecified")}</b>
                        <span class="muted">${esc(tr.reason)}</span>
                    </div>
                    <div class="transfer-actions">
                        <button class="mini" type="button" onclick="decideTransfer(${tr.id}, 'approve')">Approve</button>
                        <button class="mini btn-danger" type="button" onclick="decideTransfer(${tr.id}, 'reject')">Reject</button>
                    </div>
                </div>
            `).join("")}
        </div>` : ""}

        <div class="drawer-card">
            <h4>AI EMAIL SUMMARY</h4>
            <div class="email-body-box">${esc(t.email_summary || ({
                pending: "Generating email summary...",
                generating: "Generating email summary...",
                failed: "Summary unavailable. Please retry later.",
                not_configured: "AI summarization is not configured.",
                missing_content: "Email content unavailable for summarization."
            }[t.summary_status] || "Summary unavailable. Please retry later."))}</div>
            ${currentUser?.is_admin && t.summary_status === "generated" ? `<button class="mini" type="button" style="margin-top:8px;" onclick="retryTicketSummary('${esc(t.ticket_uuid)}')">Regenerate summary</button>` : ""}
            ${currentUser?.is_admin && ["failed", "not_configured", "missing_content"].includes(t.summary_status) ? `<button class="mini" type="button" style="margin-top:8px;" onclick="retryTicketSummary('${esc(t.ticket_uuid)}')">Retry summary</button>` : ""}
        </div>

        <div class="drawer-card">
            <h4>Original Message</h4>
            <div class="email-body-box">${esc(bodyText)}</div>
        </div>

        ${t.last_reply_excerpt ? `
        <div class="drawer-card">
            <h4>Latest Reply Excerpt</h4>
            <div class="email-body-box">${esc(t.last_reply_excerpt)}</div>
        </div>` : ""}

        ${history.length ? `
        <div class="drawer-card">
            <h4>Thread Replies (${history.length})</h4>
            ${history.slice().reverse().map(m => `
                <div style="border-top:1px solid var(--line);padding:8px 0;font-size:11.5px;">
                    <b>${esc(m.from || "Unknown")}</b> <span class="muted" style="display:inline;">· ${formatDateTime(m.date)}</span>
                    <div class="email-body-box" style="margin-top:4px;max-height:120px;">${esc(m.body || m.snippet || "")}</div>
                </div>
            `).join("")}
        </div>` : ""}
    `;
}

window.retryTicketSummary = async (ticketUuid) => {
    try {
        const updated = await api(`api/tickets/${ticketUuid}/summary`, { method: "POST" });
        if (activeDrawerTicketId === ticketUuid) renderDrawerContent(updated);
    } catch (e) {
        console.error("Failed to request email summary retry:", e?.message || e);
    }
};

// --------------------------------------------------
// EXISTING ACTIONS (PRESERVED)
// --------------------------------------------------

window.changeTicketOwner = async (id, employeeId) => {
    if (!employeeId) return;
    const actorEmail = getAhudSessionEmail() || "admin";
    try {
        await api(`api/tickets/${id}/assign`, {
            method: "POST",
            body: JSON.stringify({
                employee_id: employeeId,
                actor_id: actorEmail,
                reason: "Owner changed from dashboard"
            })
        });
        await load();
    } catch (e) {
        alert("Failed to change owner: " + (e?.message || e));
    }
};

window.reassignFromDrawer = async (id) => {
    const sel = $("#drawerAssigneeSelect");
    if (!sel || !sel.value) return;
    await window.changeTicketOwner(id, sel.value);
};

window.toggleStatus = async (id, status) => {
    const actorEmail = getAhudSessionEmail();
    if (!actorEmail) {
        showAuthGate("Please open Ticket Manager from TASK-MANAGER-HIS.");
        return;
    }

    try {
        await api(`api/tickets/${id}/status`, {
            method: "PATCH",
            body: JSON.stringify({
                status: status === "open" ? "resolved" : "open",
                actor_id: currentUser?.username || actorEmail,
                resolved_by_email: actorEmail,
                reason: "Updated from dashboard"
            })
        });
        await load();
    } catch (e) {
        alert("Failed to update status: " + (e?.message || e));
    }
};

window.submitTransferRequest = async (ev, ticketUuid) => {
    ev.preventDefault();
    const target = ($("#transferTargetSelect")?.value || "").trim() || null;
    const reason = ($("#transferReasonInput")?.value || "").trim();
    if (reason.length < 3) {
        alert("Please provide a reason (at least 3 characters).");
        return;
    }
    try {
        await api(`api/tickets/${ticketUuid}/transfer-requests`, {
            method: "POST",
            body: JSON.stringify({
                requester_id: currentUser?.username || getAhudSessionEmail(),
                requested_employee_id: target,
                reason
            })
        });
        alert("Transfer request submitted for admin approval.");
        if ($("#transferReasonInput")) $("#transferReasonInput").value = "";
        await load();
    } catch (e) {
        alert("Failed to submit transfer request: " + (e?.message || e));
    }
};

window.decideTransfer = async (requestId, decision) => {
    const note = prompt(`Optional note to ${decision} transfer request #${requestId}:`, "") || "";
    try {
        await api(`api/transfer-requests/${requestId}/decision`, {
            method: "POST",
            body: JSON.stringify({
                admin_id: currentUser?.username || getAhudSessionEmail() || "admin",
                decision,
                note
            })
        });
        await load();
    } catch (e) {
        alert(`Failed to ${decision} transfer: ` + (e?.message || e));
    }
};

// --------------------------------------------------
// SESSION SYNC FROM AHUD URL
// --------------------------------------------------

(function syncAhudSessionFromUrl() {
    try {
        const params = new URLSearchParams(window.location.search);
        const email = (params.get("ahud_email") || "").trim();
        const name = (params.get("ahud_name") || "").trim();
        const token = (params.get("ahud_token") || "").trim();
        const apiUrl = (params.get("ahud_api") || "").trim();
        if (email) localStorage.setItem("ahud_ticket_user_email", email);
        if (name) localStorage.setItem("ahud_ticket_user_name", name);
        if (token) localStorage.setItem("ahud_ticket_token", token);
        if (apiUrl) localStorage.setItem("ahud_ticket_api", apiUrl);

        if (token || email || name || apiUrl) {
            ["ahud_email", "ahud_name", "ahud_token", "ahud_api"].forEach(k => params.delete(k));
            const cleanQs = params.toString();
            const cleanUrl = `${window.location.pathname}${cleanQs ? "?" + cleanQs : ""}`;
            window.history.replaceState({}, "", cleanUrl);
        }
    } catch { }
})();

async function syncAhudEmployees() {
    try {
        const token = getAhudToken();
        const apiUrl = (localStorage.getItem("ahud_ticket_api") || "").trim().replace(/\/$/, "");
        if (!token || !apiUrl) return;
        const r = await fetch(`${apiUrl}/auth/users`, {
            headers: { Authorization: `Bearer ${token}` }
        });
        if (!r.ok) return;
        const users = await r.json();
        if (!Array.isArray(users) || users.length === 0) return;
        await api("api/employees/sync-ahud", {
            method: "POST",
            body: JSON.stringify({ users })
        });
    } catch { }
}

// --------------------------------------------------
// TIMERS & EVENT WIRING
// --------------------------------------------------

function startTimers() {
    stopTimers();
    autoRefreshTimer = setInterval(() => {
        if (!document.hidden) load({ silent: true });
    }, AUTO_REFRESH_MS);
    liveTickTimer = setInterval(() => {
        if (!document.hidden && allTickets.length) {
            renderTickets();
            if (activeDrawerTicketId) {
                const t = allTickets.find(x => x.ticket_uuid === activeDrawerTicketId);
                if (t) renderDrawerContent(t);
            }
        }
    }, LIVE_TICK_MS);
}

function stopTimers() {
    if (autoRefreshTimer) {
        clearInterval(autoRefreshTimer);
        autoRefreshTimer = null;
    }
    if (liveTickTimer) {
        clearInterval(liveTickTimer);
        liveTickTimer = null;
    }
    stopSyncPolling();
}

// --------------------------------------------------
// BACKGROUND GMAIL SYNC UI & POLLING (ADMIN ONLY)
// --------------------------------------------------

function stopSyncPolling() {
    if (syncPollTimer) {
        clearTimeout(syncPollTimer);
        syncPollTimer = null;
    }
}

function setSyncButtonState(isSyncing) {
    const b = $("#syncBtn");
    if (!b) return;
    b.disabled = Boolean(isSyncing);
    b.textContent = isSyncing ? "Syncing..." : "Sync inbox ↗";
}

function renderSyncBanner(job) {
    const banner = $("#syncStatusBanner");
    const spinner = $("#syncSpinner");
    const titleEl = $("#syncBannerTitle");
    const msgEl = $("#syncBannerMsg");
    const progWrap = $("#syncProgressWrap");
    const progBar = $("#syncProgressBar");
    const countEl = $("#syncThreadCount");
    const dismissBtn = $("#dismissSyncBannerBtn");

    if (!banner || !job || job.status === "idle") {
        if (banner) banner.style.display = "none";
        return;
    }

    banner.style.display = "flex";
    banner.classList.remove("is-running", "is-completed", "is-failed");

    if (job.status === "queued" || job.status === "running") {
        banner.classList.add("is-running");
        if (spinner) spinner.style.display = "inline-block";
        if (dismissBtn) dismissBtn.style.display = "none";
        if (titleEl) titleEl.textContent = job.status === "queued" ? "Gmail sync queued" : "Gmail sync in progress";
        if (msgEl) msgEl.textContent = job.progress_message || "Working in the background…";

        const total = Number(job.total_threads);
        const done = Number(job.processed_threads || 0);
        if (Number.isFinite(total) && total > 0) {
            const pct = Math.max(4, Math.min(100, Math.round((done / total) * 100)));
            if (progWrap) progWrap.style.display = "block";
            if (progBar) progBar.style.width = `${pct}%`;
            if (countEl) countEl.textContent = `${done}/${total} threads`;
        } else {
            if (progWrap) progWrap.style.display = "none";
            if (countEl) countEl.textContent = "";
        }
        setSyncButtonState(true);
    } else if (job.status === "completed") {
        banner.classList.add("is-completed");
        if (spinner) spinner.style.display = "none";
        if (progWrap) progWrap.style.display = "none";
        if (dismissBtn) dismissBtn.style.display = "";
        if (countEl) countEl.textContent = "";
        if (titleEl) titleEl.textContent = "Sync completed";
        if (msgEl) {
            msgEl.textContent = job.progress_message ||
                `Sync completed: ${job.created_tickets || 0} new tickets, ${job.replies_attached || 0} replies attached, ${job.duplicates_skipped || 0} duplicates skipped.`;
        }
        setSyncButtonState(false);
    } else if (job.status === "failed") {
        banner.classList.add("is-failed");
        if (spinner) spinner.style.display = "none";
        if (progWrap) progWrap.style.display = "none";
        if (dismissBtn) dismissBtn.style.display = "";
        if (countEl) countEl.textContent = "";
        if (titleEl) titleEl.textContent = "Sync failed";
        if (msgEl) msgEl.textContent = job.error_message || job.progress_message || "Gmail synchronization failed.";
        setSyncButtonState(false);
    }
}

async function pollSyncJob(jobId) {
    stopSyncPolling();
    activeSyncJobId = jobId;

    try {
        const job = await api(`api/sync/gmail/status/${encodeURIComponent(jobId)}`);
        renderSyncBanner(job);

        if (job.status === "queued" || job.status === "running") {
            syncPollTimer = setTimeout(() => pollSyncJob(jobId), SYNC_POLL_MS);
            return;
        }

        activeSyncJobId = null;
        if (job.status === "completed") {
            await load();
        }
    } catch (e) {
        console.error("Failed polling sync status:", e);
        activeSyncJobId = null;
        setSyncButtonState(false);
        renderSyncBanner({
            status: "failed",
            error_message: "Unable to check sync status. Please refresh or retry.",
        });
    }
}

async function recoverLatestSyncJob() {
    try {
        const res = await api("api/sync/gmail/status");
        const job = res?.job || (res?.job_id ? res : null);
        if (!job) return;
        if (job.status === "queued" || job.status === "running") {
            renderSyncBanner(job);
            await pollSyncJob(job.job_id);
        }
    } catch (e) {
        console.error("Failed recovering sync job:", e);
    }
}

$("#dismissSyncBannerBtn")?.addEventListener("click", () => {
    const banner = $("#syncStatusBanner");
    if (banner) banner.style.display = "none";
});

$("#syncBtn").onclick = async () => {
    if (activeSyncJobId) return;

    setSyncButtonState(true);
    renderSyncBanner({
        status: "queued",
        progress_message: "Starting background Gmail synchronization…",
    });

    try {
        await syncAhudEmployees();
        const r = await api("api/sync/gmail", { method: "POST" });
        const job = r.job || {
            job_id: r.job_id,
            status: r.status || "queued",
            progress_message: r.message || "Queued for synchronization.",
        };
        renderSyncBanner(job);
        if (job.job_id) {
            await pollSyncJob(job.job_id);
        }
    } catch (e) {
        activeSyncJobId = null;
        setSyncButtonState(false);
        renderSyncBanner({
            status: "failed",
            error_message: e?.message || "Could not start Gmail synchronization.",
        });
    }
};

$("#refreshBtn").onclick = () => load();

$("#toggleWorkloadBtn")?.addEventListener("click", () => {
    const body = $("#workloadBody");
    const btn = $("#toggleWorkloadBtn");
    if (!body || !btn) return;
    const hidden = body.style.display === "none";
    body.style.display = hidden ? "" : "none";
    btn.textContent = hidden ? "Collapse" : "Expand";
});

$("#toggleTransfersBtn")?.addEventListener("click", () => {
    const body = $("#transferList");
    const btn = $("#toggleTransfersBtn");
    if (!body || !btn) return;
    const hidden = body.style.display === "none";
    body.style.display = hidden ? "" : "none";
    btn.textContent = hidden ? "Hide" : "Show";
});

$("#manageExclusionsBtn")?.addEventListener("click", async () => {
    $("#exclusionModal").style.display = "flex";
    $("#exclusionModalStatus").textContent = "";
    await loadAssignmentExclusions();
    await searchExclusionEmployees($("#exclusionSearch")?.value || "");
});
$("#closeExclusionsBtn")?.addEventListener("click", () => { $("#exclusionModal").style.display = "none"; });
$("#exclusionModal")?.addEventListener("click", (event) => {
    if (event.target.id === "exclusionModal") event.currentTarget.style.display = "none";
});
let exclusionSearchTimer = null;
$("#exclusionSearch")?.addEventListener("input", (event) => {
    clearTimeout(exclusionSearchTimer);
    exclusionSearchTimer = setTimeout(() => searchExclusionEmployees(event.target.value), 180);
});
$("#clearEmployeeFilterBtn")?.addEventListener("click", () => {
    const sel = $("#employeeFilter");
    if (sel) sel.value = "all";
    renderWorkloadTable(dashboardData || {});
    renderEmployeeFilterNotice();
    renderTickets();
});

$$(".quick-filters .chip").forEach(btn => {
    btn.addEventListener("click", () => {
        $$(".quick-filters .chip").forEach(c => c.classList.remove("active"));
        btn.classList.add("active");
        activeQuickFilter = btn.dataset.quick || "all";
        renderTickets();
    });
});

["#search", "#categoryFilter", "#status", "#employeeFilter", "#ageingFilter"].forEach(sel => {
    const el = $(sel);
    if (!el) return;
    el.addEventListener(sel === "#search" ? "input" : "change", () => {
        if (sel === "#employeeFilter" && dashboardData) renderWorkloadTable(dashboardData);
        if (sel === "#employeeFilter") renderEmployeeFilterNotice();
        renderTickets();
    });
});

$("#sortSelect")?.addEventListener("change", (e) => {
    const v = e.target.value;
    const map = {
        priority: { key: "priority", dir: "asc" },
        received_desc: { key: "received_at", dir: "desc" },
        received_asc: { key: "received_at", dir: "asc" },
        tat_desc: { key: "tat_elapsed_seconds", dir: "desc" },
        tat_asc: { key: "tat_elapsed_seconds", dir: "asc" },
        category: { key: "category_name", dir: "asc" },
        assignee: { key: "assignee_name", dir: "asc" },
        status: { key: "status", dir: "asc" },
    };
    sortState = map[v] || { key: "priority", dir: "asc" };
    renderTickets();
});

$$(".ticket-table th.sortable").forEach(th => {
    th.addEventListener("click", () => {
        const key = th.dataset.sort;
        if (!key) return;
        if (sortState.key === key) {
            sortState.dir = sortState.dir === "asc" ? "desc" : "asc";
        } else {
            sortState = { key, dir: key === "received_at" || key === "tat_elapsed_seconds" ? "desc" : "asc" };
        }
        renderTickets();
    });
});

$("#resetFiltersBtn")?.addEventListener("click", () => {
    activeQuickFilter = "all";
    $$(".quick-filters .chip").forEach(c => c.classList.toggle("active", c.dataset.quick === "all"));
    if ($("#search")) $("#search").value = "";
    if ($("#categoryFilter")) $("#categoryFilter").value = "all";
    if ($("#status")) $("#status").value = "all";
    if ($("#employeeFilter")) $("#employeeFilter").value = "all";
    if ($("#ageingFilter")) $("#ageingFilter").value = "all";
    if ($("#sortSelect")) $("#sortSelect").value = "priority";
    sortState = { key: "priority", dir: "asc" };
    if (dashboardData) renderWorkloadTable(dashboardData);
    renderEmployeeFilterNotice();
    renderTickets();
});

$("#closeDrawerBtn")?.addEventListener("click", closeTicketDrawer);
$("#drawerBackdrop")?.addEventListener("click", closeTicketDrawer);
document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && activeDrawerTicketId) closeTicketDrawer();
});

// Workspace & Dedicated Calendar Navigation (Event Delegation)
$("#navQueueBtn")?.addEventListener("click", () => switchWorkspace("queue"));
$("#navTicketQueueBtn")?.addEventListener("click", () => switchWorkspace("ticket-queue"));
$("#navCalendarBtn")?.addEventListener("click", () => switchWorkspace("calendar"));
$("#navAssigneesBtn")?.addEventListener("click", () => switchWorkspace("admin-assignees"));
$("#navAdminTicketsBtn")?.addEventListener("click", () => switchWorkspace("admin-tickets"));
$("#navApprovalsBtn")?.addEventListener("click", () => switchWorkspace("admin-approvals"));
$("#calReturnQueueBtn")?.addEventListener("click", () => switchWorkspace("queue"));

$("#calPagePrevBtn")?.addEventListener("click", () => {
    const anchor = calSelectedDate || toIsoDate(new Date(nowUtcMs()));
    const d = parseIsoDate(anchor);
    if (calView === "month") {
        calMonth -= 1;
        if (calMonth < 0) { calMonth = 11; calYear -= 1; }
        loadCalendarSummary(calYear, calMonth);
        renderCalendarPage();
    } else if (calView === "week") {
        d.setDate(d.getDate() - 7);
        const changed = (d.getFullYear() !== calYear || d.getMonth() !== calMonth);
        calYear = d.getFullYear(); calMonth = d.getMonth();
        selectCalendarDate(toIsoDate(d), "week", changed);
    } else {
        d.setDate(d.getDate() - 1);
        const changed = (d.getFullYear() !== calYear || d.getMonth() !== calMonth);
        calYear = d.getFullYear(); calMonth = d.getMonth();
        selectCalendarDate(toIsoDate(d), "day", changed);
    }
});

$("#calPageNextBtn")?.addEventListener("click", () => {
    const anchor = calSelectedDate || toIsoDate(new Date(nowUtcMs()));
    const d = parseIsoDate(anchor);
    if (calView === "month") {
        calMonth += 1;
        if (calMonth > 11) { calMonth = 0; calYear += 1; }
        loadCalendarSummary(calYear, calMonth);
        renderCalendarPage();
    } else if (calView === "week") {
        d.setDate(d.getDate() + 7);
        const changed = (d.getFullYear() !== calYear || d.getMonth() !== calMonth);
        calYear = d.getFullYear(); calMonth = d.getMonth();
        selectCalendarDate(toIsoDate(d), "week", changed);
    } else {
        d.setDate(d.getDate() + 1);
        const changed = (d.getFullYear() !== calYear || d.getMonth() !== calMonth);
        calYear = d.getFullYear(); calMonth = d.getMonth();
        selectCalendarDate(toIsoDate(d), "day", changed);
    }
});

$("#calPageTodayBtn")?.addEventListener("click", () => {
    const today = new Date(nowUtcMs());
    const todayIso = toIsoDate(today);
    const changed = (today.getFullYear() !== calYear || today.getMonth() !== calMonth);
    calYear = today.getFullYear();
    calMonth = today.getMonth();
    selectCalendarDate(todayIso, calView, changed);
});

$("#calendarWorkspace")?.addEventListener("click", (e) => {
    const viewBtn = e.target.closest(".cal-view-btn");
    if (viewBtn) {
        const view = viewBtn.dataset.calView || "month";
        const anchor = calSelectedDate || toIsoDate(new Date(nowUtcMs()));
        const d = parseIsoDate(anchor);
        const changed = (d.getFullYear() !== calYear || d.getMonth() !== calMonth);
        calYear = d.getFullYear(); calMonth = d.getMonth();
        selectCalendarDate(anchor, view, changed);
        return;
    }

    const dateBtn = e.target.closest("[data-cal-date]");
    if (dateBtn) {
        const iso = dateBtn.dataset.calDate;
        if (!iso) return;
        const d = parseIsoDate(iso);
        const changed = (d.getFullYear() !== calYear || d.getMonth() !== calMonth);
        calYear = d.getFullYear(); calMonth = d.getMonth();
        selectCalendarDate(iso, calView, changed);
        return;
    }

    const ticketBtn = e.target.closest("[data-open-ticket]");
    if (ticketBtn) {
        const id = ticketBtn.dataset.openTicket;
        if (id) openTicketDrawer(id);
    }
});

// Keep ticket-queue inline view buttons opening the dedicated Calendar page cleanly
$("#calendarBar")?.addEventListener("click", (e) => {
    const viewBtn = e.target.closest(".cal-view-btn");
    if (!viewBtn) return;
    calView = viewBtn.dataset.calView || "month";
    switchWorkspace("calendar");
});

async function init() {
    const backBtn = $("#backToAhudBtn");
    if (backBtn) backBtn.href = getHubUrl();

    if (!getAhudToken()) {
        showAuthGate("Sign in via TASK-MANAGER-HIS (AHUD Hub) and click the Ticket Manager card to access.");
        return;
    }

    try {
        currentUser = await api("api/me");
        const pill = $("#userScopePill");
        if (pill) {
            pill.textContent = currentUser.is_admin
                ? `${currentUser.username} · All Tickets (Admin)`
                : `${currentUser.username} · My Assigned Tickets`;
        }
        showWorkspace();
        await syncAhudEmployees();
        await load();
        await recoverLatestSyncJob();
        startTimers();
    } catch (e) {
        console.error(e);
    }
}

init();
