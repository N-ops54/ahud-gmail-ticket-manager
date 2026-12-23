const $ = s => document.querySelector(s);

const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;"
}[c]));

let currentUser = null;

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
    const grid = $(".grid");
    const tickets = $(".tickets");
    const gate = $("#authGate");
    const syncBtn = $("#syncBtn");
    const pill = $("#userScopePill");
    const backLink = $("#hubBackLink");

    if (grid) grid.style.display = "none";
    if (tickets) tickets.style.display = "none";
    if (syncBtn) syncBtn.style.display = "none";
    if (pill) pill.textContent = "Not signed in";
    if (gate) gate.style.display = "block";
    if (message && $("#authGateMsg")) $("#authGateMsg").textContent = message;
    if (backLink) backLink.href = getHubUrl();
}

function showWorkspace() {
    const grid = $(".grid");
    const tickets = $(".tickets");
    const gate = $("#authGate");
    const syncBtn = $("#syncBtn");

    if (gate) gate.style.display = "none";
    if (grid) grid.style.display = "";
    if (tickets) tickets.style.display = "";
    if (syncBtn) syncBtn.style.display = "";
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
        } catch {}
        const errText = await r.text();
        showAuthGate("Your AHUD session expired or is missing. Please open Ticket Manager from TASK-MANAGER-HIS.");
        throw new Error(errText || "Unauthorized");
    }

    if (!r.ok) throw new Error(await r.text());
    return r.json();
}

function date(v) {
    try {
        return new Date(v).toLocaleDateString();
    } catch {
        return "—";
    }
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

let activeAhudEmployees = [];

async function loadTeamCoverage() {
    try {
        const emps = await api("api/employees");
        const active = (Array.isArray(emps) ? emps : []).filter(
            e => e.active && !["E001", "E002", "E003"].includes(e.employee_id)
        );
        activeAhudEmployees = active;
        const dots = $("#teamDots");
        if (!dots) return;
        if (!active.length) {
            dots.innerHTML = "<b>No active HUD assignees</b>";
            return;
        }
        const chips = active.slice(0, 3).map(e => `<i title="${esc(e.display_name)}">${esc(initialsFor(e.display_name))}</i>`).join("");
        dots.innerHTML = `${chips}<b>${active.length} active</b>`;
    } catch {}
}

async function load() {
    try {
        const [d] = await Promise.all([api("api/dashboard"), loadTeamCoverage()]);

        $("#openCount").textContent = d.open;
        $("#totalCount").textContent = d.total;
        if ($("#assignedCount")) $("#assignedCount").textContent = d.assigned ?? 0;
        $("#resolvedCount").textContent = d.resolved;
        if ($("#overdueCount")) $("#overdueCount").textContent = d.overdue ?? 0;
        $("#rate").textContent = d.resolution_rate + "%";
        $("#totalLabel").textContent = d.total + " tickets";

        const total = Math.max(1, d.total);

        $("#openBar").style.width = (d.open / total * 100) + "%";
        $("#resolvedBar").style.width = (d.resolved / total * 100) + "%";

        $("#categories").innerHTML = d.categories.map(c =>
            `<div class="catrow">
                <span>${esc(c.name)}</span>
                <b>${c.count}</b>
            </div>`
        ).join("");

        $("#latest").innerHTML = d.latest.slice(0, 4).map(t =>
            `<div class="activityitem">
                ${esc(t.subject)}
                <small>${esc(t.category_name)} · ${esc(t.status)}</small>
            </div>`
        ).join("");

        await loadTickets();

    } catch (e) {
        console.error(e);
    }
}

async function loadTickets() {
    const q = encodeURIComponent($("#search").value || "");
    const s = $("#status").value;

    const rows = await api(`api/tickets?status=${s}&q=${q}`);

    $("#ticketRows").innerHTML = rows.map(t => {
        const informational = t.status === "informational";

        return `
        <tr>
            <td>
                ${esc(t.subject)}
                <span class="muted">
                    ${esc(t.sender)} · thread
                    ${esc(t.provider_thread_id).slice(0, 12)}…
                </span>
            </td>

            <td>
                <span class="${categoryClass(t)}">
                    ${esc(t.category_name)}
                </span>
            </td>

            <td>${informational ? "—" : (() => {
                const curId = t.assignee_id || "";
                const hasCur = activeAhudEmployees.some(e => e.employee_id === curId);
                const opts = [
                    ...(!curId ? [`<option value="" selected>Unassigned</option>`] : []),
                    ...(curId && !hasCur ? [`<option value="${esc(curId)}" selected>${esc(t.assignee_name || curId)}</option>`] : []),
                    ...activeAhudEmployees.map(e => `<option value="${esc(e.employee_id)}" ${e.employee_id === curId ? "selected" : ""}>${esc(e.display_name)}</option>`),
                ].join("");
                return `<select class="owner-select" style="max-width:170px;padding:4px 8px;border-radius:8px;border:1px solid rgba(0,0,0,0.16);background:#fff;font-size:0.82rem;font-weight:600;cursor:pointer;" onchange="changeTicketOwner('${t.ticket_uuid}', this.value)">${opts}</select>`;
            })()}</td>

            <td>${date(t.received_at)}</td>

            <td>
                <span class="status ${esc(t.status)}">
                    ${informational ? "Information" : esc(t.status)}
                </span>
                ${t.is_overdue ? `<span class="status overdue">overdue</span>` : ""}
                ${t.status === "resolved" && t.resolved_by_email
                    ? `<span class="muted">by ${esc(t.resolved_by_email)}</span>`
                    : ""}
            </td>

            <td>
                ${informational
                ? '<span class="no-action">No action required</span>'
                : `<button class="mini"
                        onclick="toggleStatus('${t.ticket_uuid}','${t.status}')">
                        ${t.status === "open" ? "Resolve" : "Reopen"}
                       </button>`
            }
            </td>
        </tr>`;
    }).join("") || `
        <tr><td colspan="6">No tickets match these filters.</td></tr>
    `;
}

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
    } catch {}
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
    } catch {}
}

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

window.toggleStatus = async (id, status) => {
    const actorEmail = getAhudSessionEmail();
    if (!actorEmail) {
        showAuthGate("Please open Ticket Manager from TASK-MANAGER-HIS.");
        return;
    }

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
};

$("#syncBtn").onclick = async () => {
    const b = $("#syncBtn");
    b.disabled = true;
    b.textContent = "Syncing…";

    try {
        await syncAhudEmployees();
        const r = await api("api/sync/gmail", { method: "POST" });

        alert(
            `Sync complete\n` +
            `New tickets: ${r.created}\n` +
            `Replies attached: ${r.replies_attached}\n` +
            `Auto-resolved: ${r.auto_resolved}\n` +
            `Information reclassified: ${r.information_reclassified || 0}\n` +
            `Duplicates skipped: ${r.duplicates_skipped}`
        );

        await load();

    } catch (e) {
        alert("Gmail sync failed: " + e.message);

    } finally {
        b.disabled = false;
        b.textContent = "Sync inbox ↗";
    }
};

function setupAdminMetricFilters() {
    const nodes = document.querySelectorAll("[data-filter-status]");
    const isAdmin = Boolean(currentUser?.is_admin);
    nodes.forEach(node => {
        if (!isAdmin) {
            node.classList.remove("admin-clickable", "active-filter");
            node.removeAttribute("title");
            node.onclick = null;
            return;
        }
        const statusVal = node.getAttribute("data-filter-status");
        node.classList.add("admin-clickable");
        node.title = `Filter table by ${statusVal} tickets`;
        node.onclick = async () => {
            const statusSelect = $("#status");
            if (statusSelect) {
                statusSelect.value = statusVal;
            }
            nodes.forEach(n => n.classList.toggle("active-filter", n === node));
            await loadTickets();
            const ticketsSection = $(".tickets");
            if (ticketsSection) {
                ticketsSection.scrollIntoView({ behavior: "smooth", block: "start" });
                ticketsSection.classList.remove("jump-highlight");
                void ticketsSection.offsetWidth;
                ticketsSection.classList.add("jump-highlight");
            }
        };
    });
}

$("#search").addEventListener("input", loadTickets);
$("#status").addEventListener("change", () => {
    const cur = $("#status")?.value;
    document.querySelectorAll("[data-filter-status]").forEach(n => {
        n.classList.toggle("active-filter", Boolean(currentUser?.is_admin) && n.getAttribute("data-filter-status") === cur);
    });
    loadTickets();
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
        setupAdminMetricFilters();
        await syncAhudEmployees();
        await load();
    } catch (e) {
        console.error(e);
    }
}

init();
