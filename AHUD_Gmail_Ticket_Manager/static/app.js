
const $ = s => document.querySelector(s);

const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;"
}[c]));

async function api(path, opts = {}) {
    const r = await fetch(path, {
        headers: {
            "Content-Type": "application/json",
            ...(opts.headers || {})
        },
        ...opts
    });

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

async function load() {
    try {
        const d = await api("/api/dashboard");

        $("#openCount").textContent = d.open;
        $("#totalCount").textContent = d.total;
        $("#resolvedCount").textContent = d.resolved;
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

    const rows = await api(`/api/tickets?status=${s}&q=${q}`);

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

            <td>${informational ? "—" : esc(t.assignee_name)}</td>

            <td>${date(t.received_at)}</td>

            <td>
                <span class="status ${esc(t.status)}">
                    ${informational ? "Information" : esc(t.status)}
                </span>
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
    } catch {}
})();

async function syncAhudEmployees() {
    try {
        const token = (localStorage.getItem("ahud_ticket_token") || "").trim();
        const apiUrl = (localStorage.getItem("ahud_ticket_api") || "").trim().replace(/\/$/, "");
        if (!token || !apiUrl) return;
        const r = await fetch(`${apiUrl}/auth/users`, {
            headers: { Authorization: `Bearer ${token}` }
        });
        if (!r.ok) return;
        const users = await r.json();
        if (!Array.isArray(users) || users.length === 0) return;
        await api("/api/employees/sync-ahud", {
            method: "POST",
            body: JSON.stringify({ users })
        });
    } catch {}
}

function getAhudSessionEmail() {
    try {
        return (localStorage.getItem("ahud_ticket_user_email") || "").trim();
    } catch {
        return "";
    }
}

window.toggleStatus = async (id, status) => {
    let actorEmail = getAhudSessionEmail();
    if (!actorEmail) {
        actorEmail = (prompt("AHUD email / employee ID:", "") || "").trim();
        if (!actorEmail) return;
    }

    await api(`/api/tickets/${id}/status`, {
        method: "PATCH",
        body: JSON.stringify({
            status: status === "open" ? "resolved" : "open",
            actor_id: actorEmail,
            resolved_by_email: actorEmail,
            reason: "Updated from dashboard"
        })
    });

    await syncAhudEmployees().finally(() => load());
};

$("#syncBtn").onclick = async () => {
    const b = $("#syncBtn");
    b.disabled = true;
    b.textContent = "Syncing…";

    try {
        await syncAhudEmployees();
        const r = await api("/api/sync/gmail", { method: "POST" });

        alert(
            `Sync complete\n` +
            `New tickets: ${r.created}\n` +
            `Replies attached: ${r.replies_attached}\n` +
            `Auto-resolved: ${r.auto_resolved}\n` +
            `Information reclassified: ${r.information_reclassified || 0}\n` +
            `Duplicates skipped: ${r.duplicates_skipped}`
        );

        await syncAhudEmployees().finally(() => load());

    } catch (e) {
        alert("Gmail sync failed: " + e.message);

    } finally {
        b.disabled = false;
        b.textContent = "Sync inbox ↗";
    }
};

$("#search").addEventListener("input", loadTickets);
$("#status").addEventListener("change", loadTickets);

syncAhudEmployees().finally(() => load());
